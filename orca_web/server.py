from __future__ import annotations

import base64
import binascii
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
import shutil
import tempfile
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit
import uuid

from . import __version__, file_service, git_service
from .chat import (
    ChatManager,
    discover_available_models,
    discover_native_sessions,
    discover_slash_commands,
    probe_cli_capabilities,
)
from .models import (
    AgentType,
    Attachment,
    ConflictError,
    NotFoundError,
    OrcaError,
    PermissionMode,
    SessionMode,
    SessionRecord,
    SessionStatus,
    ValidationError,
    utc_now_iso,
)
from .pty_manager import DEFAULT_IDLE_THRESHOLD, PtyManager, detect_agents, format_pty_input
from .store import Store
from .websocket import EventHub, WebSocketError, accept_websocket, verify_origin

_MAX_JSON_BODY_BYTES = 1 * 1024 * 1024
_MAX_ATTACHMENT_BODY_BYTES = 15 * 1024 * 1024
_MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
_MAX_ATTACHMENTS_PER_MESSAGE = 6
_ALLOWED_IMAGE_TYPES: Dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
_MUTATING_METHODS = frozenset({"POST", "DELETE", "PUT", "PATCH"})
_TOKEN_LOG_RE = re.compile(r"([?&]token=)[^&\s\"']+", re.IGNORECASE)
_VALID_SESSION_MODES = {m.value for m in SessionMode}
_VALID_PERMISSION_MODES = {m.value for m in PermissionMode}
_CHAT_DEFAULT_AGENTS = frozenset({AgentType.CLAUDE.value, AgentType.CODEX.value})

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


def _parse_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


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


def _matches_image_magic(media_type: str, data: bytes) -> bool:
    if media_type == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if media_type == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if media_type == "image/gif":
        return data.startswith(b"GIF87a") or data.startswith(b"GIF89a")
    if media_type == "image/webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


def _sanitize_attachment_filename(raw: Optional[str], ext: str) -> str:
    fallback = f"image{ext}"
    if not isinstance(raw, str):
        return fallback
    cleaned = raw.replace("\\", "/").split("/")[-1]
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", "", cleaned).strip()
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned[:128]


def _validate_attachment_ids(raw: Any) -> Optional[List[str]]:
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValidationError("attachment_ids must be a list")
    if len(raw) > _MAX_ATTACHMENTS_PER_MESSAGE:
        raise ValidationError(f"At most {_MAX_ATTACHMENTS_PER_MESSAGE} attachments are allowed per message")
    result: List[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValidationError("attachment_ids must contain non-empty strings")
        result.append(item.strip())
    return result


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
        self._temp_attachments_dir: Optional[Path] = None
        if db_path == ":memory:":
            self._temp_attachments_dir = Path(tempfile.mkdtemp(prefix="orca_att_"))
            try:
                os.chmod(self._temp_attachments_dir, 0o700)
            except OSError:
                pass
            self.attachments_dir = self._temp_attachments_dir
        else:
            self.attachments_dir = Path(db_path).expanduser().resolve().parent / "attachments"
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
        self.chat_manager = ChatManager(
            store=self.store,
            on_status_change=self._on_session_status,
            on_session_updated=self._on_session_updated,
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

    def _on_session_updated(self, summary: Dict[str, Any]) -> None:
        self.event_hub.broadcast({"type": "session_updated", "session": summary})

    def broadcast_sessions_changed(self) -> None:
        self.event_hub.broadcast({"type": "sessions_changed"})

    def summarize_session(self, record: SessionRecord) -> Dict[str, Any]:
        if record.mode == SessionMode.CHAT.value:
            return self.chat_manager.summarize_record(record)
        return self.pty_manager.summarize_record(record)

    def verify_token(self, candidate: Optional[str]) -> bool:
        if not self.auth_required:
            return True
        if not candidate or not self.auth_token:
            return False
        return hmac.compare_digest(candidate, self.auth_token)

    def create_attachment(
        self,
        session_id: str,
        media_type: str,
        data_base64: str,
        filename: Optional[str] = None,
    ) -> Attachment:
        if self.store.get_session(session_id) is None:
            raise NotFoundError(f"Session not found: {session_id}")
        clean_type = media_type.strip().lower() if isinstance(media_type, str) else ""
        ext = _ALLOWED_IMAGE_TYPES.get(clean_type)
        if ext is None:
            raise ValidationError(
                "Unsupported image media_type; allowed: image/png, image/jpeg, image/webp, image/gif"
            )
        if not isinstance(data_base64, str) or not data_base64.strip():
            raise ValidationError("data_base64 is required")
        compact_b64 = "".join(data_base64.split())
        try:
            raw_bytes = base64.b64decode(compact_b64, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValidationError("Invalid base64 image data") from exc
        if not raw_bytes:
            raise ValidationError("Attachment data cannot be empty")
        if len(raw_bytes) > _MAX_ATTACHMENT_BYTES:
            raise ValidationError("Attachment exceeds maximum size of 10MB")
        if not _matches_image_magic(clean_type, raw_bytes):
            raise ValidationError("Image bytes do not match declared media_type")

        safe_name = _sanitize_attachment_filename(filename, ext)
        att_id = uuid.uuid4().hex[:12]
        session_dir = self.attachments_dir / session_id
        self.attachments_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(self.attachments_dir, 0o700)
        except OSError:
            pass
        session_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(session_dir, 0o700)
        except OSError:
            pass

        disk_path = session_dir / f"{att_id}{ext}"
        fd = os.open(str(disk_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw_bytes)
                fh.flush()
        except Exception:
            try:
                os.unlink(disk_path)
            except OSError:
                pass
            raise
        try:
            os.chmod(disk_path, 0o600)
        except OSError:
            pass

        att = Attachment(
            id=att_id,
            session_id=session_id,
            filename=safe_name,
            media_type=clean_type,
            size=len(raw_bytes),
            disk_path=str(disk_path),
            created_at=utc_now_iso(),
        )
        try:
            return self.store.create_attachment(att)
        except Exception:
            self.cleanup_attachment_file(str(disk_path))
            raise

    def clone_attachment_for_session(
        self,
        source_attachment_id: str,
        target_session_id: str,
        expected_source_session_id: Optional[str] = None,
    ) -> Optional[Attachment]:
        source = self.store.get_attachment(source_attachment_id)
        if source is None:
            return None
        if expected_source_session_id and source.session_id != expected_source_session_id:
            return None
        src_path = Path(source.disk_path)
        if not src_path.is_file():
            return None
        ext = _ALLOWED_IMAGE_TYPES.get(source.media_type) or src_path.suffix or ".png"
        new_id = uuid.uuid4().hex[:12]
        session_dir = self.attachments_dir / target_session_id
        self.attachments_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        session_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(self.attachments_dir, 0o700)
            os.chmod(session_dir, 0o700)
        except OSError:
            pass
        dst_path = session_dir / f"{new_id}{ext}"
        try:
            with open(src_path, "rb") as src_fh:
                fd = os.open(str(dst_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                try:
                    dst_fh = os.fdopen(fd, "wb")
                except Exception:
                    os.close(fd)
                    raise
                with dst_fh:
                    shutil.copyfileobj(src_fh, dst_fh)
                    dst_fh.flush()
            try:
                os.chmod(dst_path, 0o600)
            except OSError:
                pass
        except OSError:
            self.cleanup_attachment_file(str(dst_path))
            return None
        cloned = Attachment(
            id=new_id,
            session_id=target_session_id,
            filename=source.filename,
            media_type=source.media_type,
            size=source.size,
            disk_path=str(dst_path),
            created_at=utc_now_iso(),
        )
        try:
            return self.store.create_attachment(cloned)
        except Exception:
            self.cleanup_attachment_file(str(dst_path))
            raise

    def cleanup_attachment_file(self, disk_path: str) -> None:
        if not disk_path:
            return
        target = Path(disk_path)
        try:
            if target.exists():
                target.unlink()
        except OSError:
            pass
        parent = target.parent
        if parent != self.attachments_dir:
            try:
                parent.rmdir()
            except OSError:
                pass

    def cleanup_session_attachments(self, session_id: str) -> None:
        for att in self.store.list_attachments_for_session(session_id):
            self.cleanup_attachment_file(att.disk_path)
        session_dir = self.attachments_dir / session_id
        if session_dir.is_dir():
            shutil.rmtree(session_dir, ignore_errors=True)

    def hydrate_repo(self, repo_id: str) -> Dict[str, Any]:
        repo = self.store.get_repo(repo_id)
        if repo is None:
            raise NotFoundError(f"Repository not found: {repo_id}")
        if Path(repo.path).is_dir():
            try:
                live_wts = git_service.list_worktrees(repo.path)
                live_paths = {item["path"] for item in live_wts}
                for existing_wt in self.store.list_worktrees(repo.id):
                    if existing_wt.path not in live_paths:
                        for rec in self.store.list_sessions(existing_wt.id):
                            self.chat_manager.terminate_session(rec.id)
                            self.pty_manager.terminate_session(
                                rec.id, kill_tmux=True, tmux_session=rec.tmux_session
                            )
                            self.cleanup_session_attachments(rec.id)
                        self.chat_manager.terminate_for_worktree(existing_wt.id)
                        self.pty_manager.terminate_for_worktree(existing_wt.id, kill_tmux=True)
                worktrees = self.store.sync_worktrees(repo.id, live_wts)
            except OrcaError:
                worktrees = self.store.list_worktrees(repo.id)
        else:
            worktrees = self.store.list_worktrees(repo.id)

        wt_dicts: List[Dict[str, Any]] = []
        for wt in worktrees:
            sessions = [
                self.summarize_session(rec)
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
        self.chat_manager.shutdown_all()
        self.pty_manager.shutdown_all()
        self.store.close()
        if self._temp_attachments_dir is not None:
            shutil.rmtree(self._temp_attachments_dir, ignore_errors=True)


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

    def _has_unread_request_body(self) -> bool:
        if getattr(self, "_request_body_consumed", False):
            return False
        if self.headers.get("Transfer-Encoding"):
            return True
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
        if self._has_unread_request_body():
            self.close_connection = True
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        if extra_headers:
            for key, value in extra_headers:
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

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
        if self._has_unread_request_body():
            self.close_connection = True
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        if self.close_connection:
            self.send_header("Connection", "close")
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

    def _handle_ws_chat(self, session_id: str) -> None:
        app = self._app()
        try:
            chat_session = app.chat_manager.get_or_load(session_id)
        except OrcaError as exc:
            self._send_json(exc.status_code, {"error": str(exc)})
            return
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
                        raw_text = msg.get("text")
                        text = "" if raw_text is None else raw_text
                        if not isinstance(text, str):
                            raise ValidationError("text must be a string")
                        attachment_ids = _validate_attachment_ids(msg.get("attachment_ids"))
                        if not text.strip() and not attachment_ids:
                            continue
                        perm = msg.get("permission_mode")
                        model = msg.get("model")
                        app.chat_manager.send_message(
                            session_id,
                            text,
                            permission_mode=perm if isinstance(perm, str) else None,
                            model=model if isinstance(model, str) else None,
                            attachment_ids=attachment_ids,
                        )
                    elif msg_type == "steer":
                        raw_text = msg.get("text")
                        text = "" if raw_text is None else raw_text
                        if not isinstance(text, str):
                            raise ValidationError("text must be a string")
                        attachment_ids = _validate_attachment_ids(msg.get("attachment_ids"))
                        if not text.strip() and not attachment_ids:
                            continue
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
            refresh = _parse_bool(query.get("refresh", [None])[0], default=False)
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "version": __version__,
                    "tmux_available": bool(app.pty_manager.use_tmux),
                    "detected_agents": [a.to_dict() for a in detect_agents()],
                    "cli_capabilities": probe_cli_capabilities(force_refresh=refresh),
                    "available_models": discover_available_models(app.store, force_refresh=refresh),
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
                    app.chat_manager.terminate_session(rec.id)
                    app.pty_manager.terminate_session(
                        rec.id, kill_tmux=True, tmux_session=rec.tmux_session
                    )
                    app.cleanup_session_attachments(rec.id)
                app.chat_manager.terminate_for_worktree(wt.id)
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
            wt_session_ids = [rec.id for rec in app.store.list_sessions(wt.id)]
            for rec in app.store.list_sessions(wt.id):
                app.chat_manager.terminate_session(rec.id)
                app.pty_manager.terminate_session(
                    rec.id, kill_tmux=True, tmux_session=rec.tmux_session
                )
            app.chat_manager.terminate_for_worktree(wt.id)
            app.pty_manager.terminate_for_worktree(wt.id, kill_tmux=True)
            git_service.remove_worktree(repo.path, wt.path, force=force)
            for rec_id in wt_session_ids:
                app.cleanup_session_attachments(rec_id)
            app.store.delete_worktree(wt.id)
            app.broadcast_sessions_changed()
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        if len(parts) == 4 and parts[:2] == ["api", "worktrees"] and parts[3] == "files" and method == "GET":
            wt_id = parts[2]
            wt = app.store.get_worktree(wt_id)
            if wt is None:
                raise NotFoundError(f"Worktree not found: {wt_id}")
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
            return

        if len(parts) == 4 and parts[:2] == ["api", "worktrees"] and parts[3] == "file":
            wt_id = parts[2]
            wt = app.store.get_worktree(wt_id)
            if wt is None:
                raise NotFoundError(f"Worktree not found: {wt_id}")
            if method == "GET":
                rel_path = query.get("path", [None])[0]
                if not isinstance(rel_path, str) or not rel_path.strip():
                    raise ValidationError("path query parameter is required")
                self._send_json(HTTPStatus.OK, file_service.read_file(wt.path, rel_path))
                return
            if method == "PUT":
                body = self._read_json_body()
                rel_path = body.get("path")
                content = body.get("content")
                if not isinstance(rel_path, str) or not rel_path.strip():
                    raise ValidationError("path is required")
                if not isinstance(content, str):
                    raise ValidationError("content must be a string")
                self._send_json(HTTPStatus.OK, file_service.write_file(wt.path, rel_path, content))
                return

        if len(parts) == 4 and parts[:2] == ["api", "worktrees"] and parts[3] == "native-sessions" and method == "GET":
            wt_id = parts[2]
            wt = app.store.get_worktree(wt_id)
            if wt is None:
                raise NotFoundError(f"Worktree not found: {wt_id}")
            self._send_json(HTTPStatus.OK, {"sessions": discover_native_sessions(wt.path)})
            return

        if (
            len(parts) == 5
            and parts[:2] == ["api", "worktrees"]
            and parts[3] == "native-sessions"
            and parts[4] == "import"
            and method == "POST"
        ):
            wt_id = parts[2]
            wt = app.store.get_worktree(wt_id)
            if wt is None:
                raise NotFoundError(f"Worktree not found: {wt_id}")
            body = self._read_json_body()
            agent_type = body.get("agent_type")
            provider_sid = body.get("provider_session_id")
            title = body.get("title")
            if not isinstance(agent_type, str) or not agent_type.strip():
                raise ValidationError("agent_type is required")
            if not isinstance(provider_sid, str) or not provider_sid.strip():
                raise ValidationError("provider_session_id is required")
            if title is not None and not isinstance(title, str):
                raise ValidationError("title must be a string")
            imported = app.chat_manager.import_native_session(
                worktree=wt,
                agent_type=agent_type.strip(),
                provider_session_id=provider_sid.strip(),
                title=title,
            )
            app.broadcast_sessions_changed()
            self._send_json(HTTPStatus.CREATED, {"session": imported.summary()})
            return

        if parts == ["api", "sessions"] and method == "GET":
            sessions = [app.summarize_session(rec) for rec in app.store.list_sessions()]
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
            env_overrides = body.get("env")
            if env_overrides is not None and not isinstance(env_overrides, dict):
                raise ValidationError("env must be an object")

            raw_mode = body.get("mode")
            if raw_mode is not None:
                if not isinstance(raw_mode, str) or raw_mode not in _VALID_SESSION_MODES:
                    raise ValidationError("mode must be 'chat' or 'terminal'")

            if agent_type in _CHAT_DEFAULT_AGENTS:
                if raw_mode == SessionMode.TERMINAL.value:
                    raise ValidationError("Use Chat mode for claude/codex")
                mode = SessionMode.CHAT.value
            elif agent_type in (AgentType.SHELL.value, AgentType.CUSTOM.value):
                if raw_mode == SessionMode.CHAT.value:
                    raise ValidationError("Chat mode only supports claude or codex")
                mode = SessionMode.TERMINAL.value
            else:
                raise ValidationError(f"Unsupported agent_type: {agent_type}")

            permission_mode = (
                PermissionMode.DEFAULT.value
                if body.get("permission_mode") is None
                else body.get("permission_mode")
            )
            if not isinstance(permission_mode, str) or permission_mode not in _VALID_PERMISSION_MODES:
                raise ValidationError("Invalid permission_mode")
            model = "" if body.get("model") is None else body.get("model")
            if not isinstance(model, str):
                raise ValidationError("model must be a string")
            reasoning_effort = "" if body.get("reasoning_effort") is None else body.get("reasoning_effort")
            if not isinstance(reasoning_effort, str):
                raise ValidationError("reasoning_effort must be a string")
            provider_sid = "" if body.get("provider_session_id") is None else body.get("provider_session_id")
            if not isinstance(provider_sid, str):
                raise ValidationError("provider_session_id must be a string")

            if mode == SessionMode.CHAT.value:
                chat_live = app.chat_manager.create_session(
                    worktree_id=wt.id,
                    cwd=wt.path,
                    agent_type=agent_type,
                    title=title,
                    permission_mode=permission_mode,
                    model=model,
                    reasoning_effort=reasoning_effort,
                    provider_session_id=provider_sid,
                    env_overrides=env_overrides,
                )
                try:
                    app.store.create_session(chat_live.record)
                except Exception:
                    app.chat_manager.terminate_session(chat_live.record.id)
                    raise
                app.broadcast_sessions_changed()
                self._send_json(HTTPStatus.CREATED, {"session": chat_live.summary()})
                return

            cols = 120 if body.get("cols") is None else body.get("cols")
            rows = 36 if body.get("rows") is None else body.get("rows")
            if isinstance(cols, bool) or isinstance(rows, bool) or not isinstance(cols, int) or not isinstance(rows, int):
                raise ValidationError("cols and rows must be integers")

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

        if len(parts) == 3 and parts[:2] == ["api", "sessions"] and method == "PATCH":
            sid = parts[2]
            existing = app.store.get_session(sid)
            if existing is None:
                raise NotFoundError(f"Session not found: {sid}")
            body = self._read_json_body()
            fields: Dict[str, Any] = {}
            if "title" in body and body["title"] is not None:
                new_title = body["title"]
                if not isinstance(new_title, str) or not new_title.strip():
                    raise ValidationError("title must be a non-empty string")
                fields["title"] = new_title.strip()
                fields["title_source"] = "user"
            if "permission_mode" in body and body["permission_mode"] is not None:
                perm = body["permission_mode"]
                if not isinstance(perm, str) or perm not in _VALID_PERMISSION_MODES:
                    raise ValidationError("Invalid permission_mode")
                fields["permission_mode"] = perm
            if "model" in body and body["model"] is not None:
                model_val = body["model"]
                if not isinstance(model_val, str):
                    raise ValidationError("model must be a string")
                fields["model"] = model_val.strip()
            if "reasoning_effort" in body and body["reasoning_effort"] is not None:
                effort_val = body["reasoning_effort"]
                if not isinstance(effort_val, str):
                    raise ValidationError("reasoning_effort must be a string")
                clean_effort = effort_val.strip()
                if clean_effort and not re.match(r"^[a-zA-Z0-9_-]{1,32}$", clean_effort):
                    raise ValidationError("Invalid reasoning_effort")
                fields["reasoning_effort"] = clean_effort
            if "archived" in body and body["archived"] is not None:
                archived_val = body["archived"]
                if not isinstance(archived_val, bool):
                    raise ValidationError("archived must be a boolean")
                fields["archived"] = archived_val

            if existing.mode == SessionMode.CHAT.value:
                chat_live = app.chat_manager.get_or_load(sid) if fields else app.chat_manager.get(sid)
                if chat_live is not None:
                    summary = chat_live.update_settings(**fields) if fields else chat_live.summary()
                else:
                    summary = app.summarize_session(existing)
            else:
                pty_live = app.pty_manager.get(sid)
                if fields.get("archived") is True and pty_live is not None:
                    if pty_live.summary().get("status") in (
                        SessionStatus.RUNNING.value,
                        SessionStatus.NEEDS_INPUT.value,
                    ):
                        raise ConflictError("Stop the active session before archiving")
                updated = app.store.update_session(sid, **fields) if fields else existing
                if updated is None:
                    raise NotFoundError(f"Session not found: {sid}")
                if pty_live is not None:
                    pty_live.record = updated
                summary = app.summarize_session(updated)
                app._on_session_updated(summary)
            self._send_json(HTTPStatus.OK, {"session": summary})
            return

        if len(parts) == 3 and parts[:2] == ["api", "sessions"] and method == "DELETE":
            sid = parts[2]
            db_rec = app.store.get_session(sid)
            existed_live = (
                app.pty_manager.get(sid) is not None or app.chat_manager.get(sid) is not None
            )
            if db_rec is None and not existed_live:
                raise NotFoundError(f"Session not found: {sid}")
            kill_tmux = _parse_bool(query.get("kill_tmux", [None])[0], default=True)
            app.chat_manager.terminate_session(sid)
            app.pty_manager.terminate_session(
                sid,
                kill_tmux=kill_tmux,
                tmux_session=db_rec.tmux_session if db_rec is not None else None,
            )
            app.cleanup_session_attachments(sid)
            app.store.delete_session(sid)
            app.broadcast_sessions_changed()
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "attachments" and method == "POST":
            sid = parts[2]
            if app.store.get_session(sid) is None:
                raise NotFoundError(f"Session not found: {sid}")
            body = self._read_json_body(max_bytes=_MAX_ATTACHMENT_BODY_BYTES)
            media_type = body.get("media_type")
            data_base64 = body.get("data_base64")
            filename = body.get("filename")
            if not isinstance(media_type, str) or not media_type.strip():
                raise ValidationError("media_type is required")
            if not isinstance(data_base64, str) or not data_base64.strip():
                raise ValidationError("data_base64 is required")
            if filename is not None and not isinstance(filename, str):
                raise ValidationError("filename must be a string")
            att = app.create_attachment(
                session_id=sid,
                media_type=media_type,
                data_base64=data_base64,
                filename=filename,
            )
            self._send_json(HTTPStatus.CREATED, {"attachment": att.to_public_dict()})
            return

        if len(parts) == 3 and parts[:2] == ["api", "attachments"]:
            att_id = parts[2]
            att = app.store.get_attachment(att_id)
            if att is None:
                raise NotFoundError(f"Attachment not found: {att_id}")
            if method == "GET":
                file_path = Path(att.disk_path)
                if not file_path.is_file():
                    raise NotFoundError(f"Attachment file not found: {att_id}")
                raw = file_path.read_bytes()
                if self._has_unread_request_body():
                    self.close_connection = True
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", att.media_type)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "private, max-age=3600")
                if self.close_connection:
                    self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                return
            if method == "DELETE":
                app.store.delete_attachment(att_id)
                app.cleanup_attachment_file(att.disk_path)
                self._send_json(HTTPStatus.OK, {"ok": True})
                return

        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "commands" and method == "GET":
            sid = parts[2]
            rec = app.store.get_session(sid)
            if rec is None:
                raise NotFoundError(f"Session not found: {sid}")
            refresh = _parse_bool(query.get("refresh", [None])[0], default=False)
            commands = discover_slash_commands(rec.agent_type, cwd=rec.cwd, force_refresh=refresh)
            self._send_json(
                HTTPStatus.OK,
                {"agent_type": rec.agent_type, "commands": commands},
            )
            return

        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "messages":
            sid = parts[2]
            if method == "GET":
                rec = app.store.get_session(sid)
                if rec is None:
                    raise NotFoundError(f"Session not found: {sid}")
                live_chat = app.chat_manager.get(sid)
                messages = [m.to_dict() for m in app.store.list_chat_messages(sid)]
                pending = live_chat.pending_approvals_list() if live_chat is not None else []
                context_usage = live_chat.context_usage_snapshot() if live_chat is not None else None
                todos = live_chat.todos_snapshot() if live_chat is not None else []
                activity = live_chat.activity_snapshot() if live_chat is not None else ""
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "session": app.summarize_session(rec),
                        "messages": messages,
                        "pending_approvals": pending,
                        "context_usage": context_usage,
                        "todos": todos,
                        "activity": activity,
                    },
                )
                return
            if method == "POST":
                body = self._read_json_body()
                raw_text = body.get("text")
                text = "" if raw_text is None else raw_text
                if not isinstance(text, str):
                    raise ValidationError("text must be a string")
                attachment_ids = _validate_attachment_ids(body.get("attachment_ids"))
                if not text.strip() and not attachment_ids:
                    raise ValidationError("text or attachment_ids is required")
                perm = body.get("permission_mode")
                if perm is not None and not isinstance(perm, str):
                    raise ValidationError("permission_mode must be a string")
                model_val = body.get("model")
                if model_val is not None and not isinstance(model_val, str):
                    raise ValidationError("model must be a string")
                user_msg, summary = app.chat_manager.send_message(
                    sid,
                    text,
                    permission_mode=perm,
                    model=model_val,
                    attachment_ids=attachment_ids,
                )
                self._send_json(
                    HTTPStatus.ACCEPTED,
                    {"message": user_msg.to_dict(), "session": summary},
                )
                return

        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "steer" and method == "POST":
            sid = parts[2]
            body = self._read_json_body()
            raw_text = body.get("text")
            text = "" if raw_text is None else raw_text
            if not isinstance(text, str):
                raise ValidationError("text must be a string")
            attachment_ids = _validate_attachment_ids(body.get("attachment_ids"))
            if not text.strip() and not attachment_ids:
                raise ValidationError("text or attachment_ids is required")
            user_msg, summary = app.chat_manager.steer_message(
                sid,
                text,
                attachment_ids=attachment_ids,
            )
            self._send_json(
                HTTPStatus.ACCEPTED,
                {"message": user_msg.to_dict(), "session": summary},
            )
            return

        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "rewind" and method == "POST":
            sid = parts[2]
            body = self._read_json_body()
            message_id = body.get("message_id")
            if not isinstance(message_id, str) or not message_id.strip():
                raise ValidationError("message_id is required")
            result = app.chat_manager.rewind_session(sid, message_id.strip())
            self._send_json(HTTPStatus.OK, result)
            return

        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "fork" and method == "POST":
            sid = parts[2]
            body = self._read_json_body()
            turn_message_id = body.get("turn_message_id")
            if turn_message_id is not None and not isinstance(turn_message_id, str):
                raise ValidationError("turn_message_id must be a string")
            title = body.get("title")
            if title is not None and not isinstance(title, str):
                raise ValidationError("title must be a string")
            result = app.chat_manager.fork_session(
                sid,
                turn_message_id=turn_message_id,
                title=title,
                clone_attachment=app.clone_attachment_for_session,
                cleanup_attachments=app.cleanup_session_attachments,
            )
            app.broadcast_sessions_changed()
            self._send_json(HTTPStatus.CREATED, result)
            return

        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "interrupt" and method == "POST":
            sid = parts[2]
            self._read_json_body()
            app.chat_manager.interrupt(sid)
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        if len(parts) == 5 and parts[:2] == ["api", "sessions"] and parts[3] == "approvals" and method == "POST":
            sid = parts[2]
            req_id = parts[4]
            body = self._read_json_body()
            decision = body.get("decision")
            if not isinstance(decision, str) or not decision.strip():
                raise ValidationError("decision is required")
            message = body.get("message")
            if message is not None and not isinstance(message, str):
                raise ValidationError("message must be a string")
            answers = _validate_approval_answers(body.get("answers"))
            app.chat_manager.resolve_approval(
                sid,
                req_id,
                decision.strip(),
                message=message or "",
                answers=answers,
            )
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
