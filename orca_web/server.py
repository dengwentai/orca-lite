from __future__ import annotations

import base64
import binascii
import hashlib
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import tempfile
from typing import Any, BinaryIO, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit

from . import __version__, file_service, git_service
from .chat import (
    ChatManager,
    discover_available_models,
    discover_native_sessions,
    discover_slash_commands,
    probe_cli_capabilities,
)
from .models import (
    CHAT_AGENT_TYPES,
    MAX_ATTACHMENTS_PER_MESSAGE,
    AgentType,
    Attachment,
    ConflictError,
    NotFoundError,
    OrcaError,
    Repo,
    SessionMode,
    SessionRecord,
    SessionStatus,
    ValidationError,
    Worktree,
    new_id,
    normalize_permission_mode,
    resolve_binary,
    utc_now_iso,
    validate_reasoning_effort,
)
from .pty_manager import DEFAULT_IDLE_THRESHOLD, PtyManager, detect_agents, format_pty_input
from .store import Store
from .websocket import EventHub, WebSocketConnection, WebSocketError, accept_websocket, verify_origin

_MAX_JSON_BODY_BYTES = 1 * 1024 * 1024
_MAX_ATTACHMENT_BODY_BYTES = 15 * 1024 * 1024
_MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
_ALLOWED_IMAGE_TYPES: Dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
_MUTATING_METHODS = frozenset({"POST", "DELETE", "PUT", "PATCH"})
_TOKEN_LOG_RE = re.compile(r"([?&]token=)[^&\s\"']+", re.IGNORECASE)
_VALID_SESSION_MODES = {m.value for m in SessionMode}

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
    if len(raw) > MAX_ATTACHMENTS_PER_MESSAGE:
        raise ValidationError(f"At most {MAX_ATTACHMENTS_PER_MESSAGE} attachments are allowed per message")
    result: List[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValidationError("attachment_ids must contain non-empty strings")
        result.append(item.strip())
    return result


def _require_worktree(app: OrcaApp, wt_id: str) -> Worktree:
    wt = app.store.get_worktree(wt_id)
    if wt is None:
        raise NotFoundError(f"Worktree not found: {wt_id}")
    return wt


def _require_session(app: OrcaApp, sid: str) -> SessionRecord:
    rec = app.store.get_session(sid)
    if rec is None:
        raise NotFoundError(f"Session not found: {sid}")
    return rec


def _resolve_dispatch_repo(app: OrcaApp, repo_ref: str) -> Repo:
    repos = app.store.list_repos()
    avail = ", ".join(r.name for r in repos) if repos else "(none)"
    for r in repos:
        if r.id == repo_ref:
            return r
    exact_name = [r for r in repos if r.name == repo_ref]
    if len(exact_name) == 1:
        return exact_name[0]
    if len(exact_name) > 1:
        ids = ", ".join(f"{r.name} ({r.id})" for r in exact_name)
        raise ValidationError(f"Ambiguous repository '{repo_ref}': {ids}. Available repos: {avail}")
    lower_ref = repo_ref.lower()
    ci_name = [r for r in repos if r.name.lower() == lower_ref]
    if len(ci_name) == 1:
        return ci_name[0]
    if len(ci_name) > 1:
        ids = ", ".join(f"{r.name} ({r.id})" for r in ci_name)
        raise ValidationError(f"Ambiguous repository '{repo_ref}': {ids}. Available repos: {avail}")
    raise ValidationError(f"Repository not found: '{repo_ref}'. Available repos: {avail}")


def _resolve_dispatch_worktree(worktrees: List[Worktree], repo: Repo, wt_ref: str) -> Worktree:
    avail = ", ".join(f"{w.name} ({w.branch})" for w in worktrees) if worktrees else "(none)"
    for w in worktrees:
        if w.id == wt_ref:
            return w
    exact_name = [w for w in worktrees if w.name == wt_ref]
    if len(exact_name) == 1:
        return exact_name[0]
    if len(exact_name) > 1:
        ids = ", ".join(f"{w.name} ({w.id})" for w in exact_name)
        raise ValidationError(f"Ambiguous worktree '{wt_ref}' in '{repo.name}': {ids}. Available worktrees: {avail}")
    exact_branch = [w for w in worktrees if w.branch == wt_ref]
    if len(exact_branch) == 1:
        return exact_branch[0]
    if len(exact_branch) > 1:
        ids = ", ".join(f"{w.name} ({w.id})" for w in exact_branch)
        raise ValidationError(f"Ambiguous worktree '{wt_ref}' in '{repo.name}': {ids}. Available worktrees: {avail}")
    lower_ref = wt_ref.lower()
    ci_matches = [w for w in worktrees if w.name.lower() == lower_ref or w.branch.lower() == lower_ref]
    if len(ci_matches) == 1:
        return ci_matches[0]
    if len(ci_matches) > 1:
        ids = ", ".join(f"{w.name} ({w.id})" for w in ci_matches)
        raise ValidationError(f"Ambiguous worktree '{wt_ref}' in '{repo.name}': {ids}. Available worktrees: {avail}")
    raise ValidationError(f"Worktree not found in '{repo.name}': '{wt_ref}'. Available worktrees: {avail}")


def _parse_chat_input(
    payload: Dict[str, Any],
    *,
    require_non_empty: bool = True,
) -> Optional[Tuple[str, Optional[List[str]]]]:
    raw_text = payload.get("text")
    text = "" if raw_text is None else raw_text
    if not isinstance(text, str):
        raise ValidationError("text must be a string")
    attachment_ids = _validate_attachment_ids(payload.get("attachment_ids"))
    if not text.strip() and not attachment_ids:
        if require_non_empty:
            raise ValidationError("text or attachment_ids is required")
        return None
    return text, attachment_ids


def _build_sender_metadata(app: OrcaApp, body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    raw_from = body.get("from_session_id")
    if raw_from is None:
        return None
    if not isinstance(raw_from, str):
        raise ValidationError("from_session_id must be a string")
    from_sid = raw_from.strip()
    if not from_sid:
        return None
    from_rec = app.store.get_session(from_sid)
    from_title = from_rec.title if from_rec is not None else ""
    return {
        "source": "orca-ctl",
        "from_session_id": from_sid,
        "from_session_title": from_title,
    }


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
        self.server_url: str = ""
        self._bin_dir: str = str((Path(__file__).resolve().parent.parent / "bin").resolve())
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
            control_env_provider=self.build_agent_control_env,
            orca_ctl_enabled_provider=self.is_orca_ctl_enabled,
        )

    def is_orca_ctl_enabled(self) -> bool:
        return _parse_bool(self.store.get_setting("orca_ctl_enabled", "1"), default=True)

    def get_settings(self) -> Dict[str, Any]:
        return {"orca_ctl_enabled": self.is_orca_ctl_enabled()}

    def update_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        changed = False
        for key, val in updates.items():
            if key == "orca_ctl_enabled":
                if not isinstance(val, bool):
                    raise ValidationError("orca_ctl_enabled must be a boolean")
                self.store.set_setting("orca_ctl_enabled", "1" if val else "0")
                changed = True
            else:
                raise ValidationError(f"Unsupported setting: {key}")
        settings = self.get_settings()
        if changed:
            self.event_hub.broadcast({"type": "settings_updated", "settings": settings})
        return settings

    def set_server_url(self, host: str, port: int) -> None:
        clean_host = (host or "").strip()
        if clean_host in ("", "0.0.0.0", "::", "[::]"):
            clean_host = "127.0.0.1"
        elif ":" in clean_host and not clean_host.startswith("["):
            clean_host = f"[{clean_host}]"
        self.server_url = f"http://{clean_host}:{int(port)}"

    def build_agent_control_env(
        self,
        session_id: str,
        worktree_id: str,
        parent_session_id: str = "",
    ) -> Dict[str, str]:
        if not self.server_url or not self.is_orca_ctl_enabled():
            return {}
        env: Dict[str, str] = {
            "ORCA_WEB_URL": self.server_url,
            "ORCA_WEB_SESSION_ID": session_id,
            "ORCA_WEB_WORKTREE_ID": worktree_id,
        }
        clean_parent = (parent_session_id or "").strip()
        if clean_parent:
            env["ORCA_WEB_PARENT_SESSION_ID"] = clean_parent
        if self.auth_required and self.auth_token:
            env["ORCA_WEB_TOKEN"] = self.auth_token
        base_path = os.environ.get("PATH", "")
        path_parts = [p for p in base_path.split(os.pathsep) if p and p != self._bin_dir]
        env["PATH"] = f"{self._bin_dir}{os.pathsep}{os.pathsep.join(path_parts)}" if path_parts else self._bin_dir
        return env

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

    def _write_attachment_file(
        self,
        session_id: str,
        att_id: str,
        ext: str,
        writer: Callable[[BinaryIO], None],
    ) -> Path:
        session_dir = self.attachments_dir / session_id
        self.attachments_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        session_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(self.attachments_dir, 0o700)
            os.chmod(session_dir, 0o700)
        except OSError:
            pass
        disk_path = session_dir / f"{att_id}{ext}"
        fd = os.open(str(disk_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            try:
                fh = os.fdopen(fd, "wb")
            except Exception:
                os.close(fd)
                raise
            with fh:
                writer(fh)
                fh.flush()
        except Exception:
            self.cleanup_attachment_file(str(disk_path))
            raise
        try:
            os.chmod(disk_path, 0o600)
        except OSError:
            pass
        return disk_path

    def create_attachment(
        self,
        session_id: str,
        media_type: str,
        data_base64: str,
        filename: Optional[str] = None,
    ) -> Attachment:
        _require_session(self, session_id)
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
        att_id = new_id()
        disk_path = self._write_attachment_file(
            session_id,
            att_id,
            ext,
            lambda fh: fh.write(raw_bytes),
        )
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
        cloned_id = new_id()
        try:
            with open(src_path, "rb") as src_fh:
                dst_path = self._write_attachment_file(
                    target_session_id,
                    cloned_id,
                    ext,
                    lambda dst_fh: shutil.copyfileobj(src_fh, dst_fh),
                )
        except OSError:
            return None
        cloned = Attachment(
            id=cloned_id,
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

    def terminate_worktree_sessions(
        self,
        worktree_id: str,
        *,
        cleanup_attachments: bool = True,
    ) -> List[str]:
        session_ids: List[str] = []
        for rec in self.store.list_sessions(worktree_id):
            session_ids.append(rec.id)
            self.chat_manager.terminate_session(rec.id)
            self.pty_manager.terminate_session(
                rec.id, kill_tmux=True, tmux_session=rec.tmux_session
            )
            if cleanup_attachments:
                self.cleanup_session_attachments(rec.id)
        self.chat_manager.terminate_for_worktree(worktree_id)
        self.pty_manager.terminate_for_worktree(worktree_id, kill_tmux=True)
        return session_ids

    def hydrate_repo(self, repo_id: str, *, include_git_status: bool = True) -> Dict[str, Any]:
        repo = self.store.get_repo(repo_id)
        if repo is None:
            raise NotFoundError(f"Repository not found: {repo_id}")
        if include_git_status and Path(repo.path).is_dir():
            try:
                live_wts = git_service.list_worktrees(repo.path)
                live_paths = {item["path"] for item in live_wts}
                for existing_wt in self.store.list_worktrees(repo.id):
                    if existing_wt.path not in live_paths:
                        self.terminate_worktree_sessions(existing_wt.id, cleanup_attachments=True)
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
            item["dirty_count"] = git_service.get_dirty_count(wt.path) if include_git_status else 0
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
        if live is None and rec is None:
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
                        model = msg.get("model")
                        app.chat_manager.send_message(
                            session_id,
                            text,
                            permission_mode=perm,
                            model=model if isinstance(model, str) else None,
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
            include_git_status = _parse_bool(query.get("include_git_status", [None])[0], default=True)
            repos = [
                app.hydrate_repo(r.id, include_git_status=include_git_status)
                for r in app.store.list_repos()
            ]
            self._send_json(HTTPStatus.OK, {"repos": repos})
            return True

        if parts == ["api", "repos"] and method == "POST":
            body = self._read_json_body()
            path = body.get("path")
            if not isinstance(path, str) or not path.strip():
                raise ValidationError("Repository path is required")
            info = git_service.inspect_repo(path)
            repo = app.store.upsert_repo(info["name"], info["path"], info["default_branch"])
            live_wts = git_service.list_worktrees(repo.path)
            app.store.sync_worktrees(repo.id, live_wts)
            app.broadcast_sessions_changed()
            self._send_json(HTTPStatus.CREATED, {"repo": app.hydrate_repo(repo.id)})
            return True

        if len(parts) == 3 and parts[:2] == ["api", "repos"] and method == "DELETE":
            repo_id = parts[2]
            if app.store.get_repo(repo_id) is None:
                raise NotFoundError(f"Repository not found: {repo_id}")
            for wt in app.store.list_worktrees(repo_id):
                app.terminate_worktree_sessions(wt.id, cleanup_attachments=True)
            app.store.delete_repo(repo_id)
            app.broadcast_sessions_changed()
            self._send_json(HTTPStatus.OK, {"ok": True})
            return True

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
            app.broadcast_sessions_changed()
            self._send_json(HTTPStatus.CREATED, {"worktree": wt_dict})
            return True
        return False

    def _handle_files_api(self, method: str, parts: List[str], query: Dict[str, List[str]]) -> bool:
        app = self._app()
        if len(parts) == 4 and parts[:2] == ["api", "worktrees"] and parts[3] == "files" and method == "GET":
            wt = _require_worktree(app, parts[2])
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
            wt = _require_worktree(app, parts[2])
            if method == "GET":
                rel_path = query.get("path", [None])[0]
                if not isinstance(rel_path, str) or not rel_path.strip():
                    raise ValidationError("path query parameter is required")
                self._send_json(HTTPStatus.OK, file_service.read_file(wt.path, rel_path))
                return True
            if method == "PUT":
                body = self._read_json_body()
                rel_path = body.get("path")
                content = body.get("content")
                if not isinstance(rel_path, str) or not rel_path.strip():
                    raise ValidationError("path is required")
                if not isinstance(content, str):
                    raise ValidationError("content must be a string")
                self._send_json(HTTPStatus.OK, file_service.write_file(wt.path, rel_path, content))
                return True
        return False

    def _handle_git_api(self, method: str, parts: List[str], query: Dict[str, List[str]]) -> bool:
        if not (len(parts) == 5 and parts[:2] == ["api", "worktrees"] and parts[3] == "git"):
            return False
        wt = _require_worktree(self._app(), parts[2])
        action = parts[4]
        if action == "status" and method == "GET":
            self._send_json(HTTPStatus.OK, git_service.get_status(wt.path))
            return True
        if action == "diff" and method == "GET":
            path_param = query.get("path", [None])[0]
            staged = _parse_bool(query.get("staged", [None])[0], default=False)
            self._send_json(HTTPStatus.OK, git_service.get_diff(wt.path, path=path_param, staged=staged))
            return True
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
            return True
        if action == "unstage" and method == "POST":
            body = self._read_json_body()
            path_val = body.get("path")
            if not isinstance(path_val, str) or not path_val.strip():
                raise ValidationError("path is required")
            git_service.unstage_file(wt.path, path_val)
            self._send_json(HTTPStatus.OK, {"ok": True})
            return True
        if action == "commit" and method == "POST":
            body = self._read_json_body()
            message = body.get("message")
            if not isinstance(message, str) or not message.strip():
                raise ValidationError("Commit message is required")
            commit_hash = git_service.commit(wt.path, message)
            self._send_json(HTTPStatus.OK, {"ok": True, "commit_hash": commit_hash})
            return True
        return False

    def _handle_worktrees_api(self, method: str, parts: List[str], query: Dict[str, List[str]]) -> bool:
        app = self._app()
        if len(parts) == 3 and parts[:2] == ["api", "worktrees"] and method == "DELETE":
            wt = _require_worktree(app, parts[2])
            if wt.is_main:
                raise ValidationError("Cannot remove the main worktree")
            repo = app.store.get_repo(wt.repo_id)
            if repo is None:
                raise NotFoundError(f"Repository not found: {wt.repo_id}")
            force = _parse_bool(query.get("force", [None])[0], default=False)
            if not force and Path(wt.path).is_dir():
                if git_service.get_status(wt.path)["files"]:
                    raise ValidationError("Worktree has uncommitted changes; pass force=true to remove")
            wt_session_ids = app.terminate_worktree_sessions(wt.id, cleanup_attachments=False)
            git_service.remove_worktree(repo.path, wt.path, force=force)
            for rec_id in wt_session_ids:
                app.cleanup_session_attachments(rec_id)
            app.store.delete_worktree(wt.id)
            app.broadcast_sessions_changed()
            self._send_json(HTTPStatus.OK, {"ok": True})
            return True

        if len(parts) == 4 and parts[:2] == ["api", "worktrees"] and parts[3] == "native-sessions" and method == "GET":
            wt = _require_worktree(app, parts[2])
            self._send_json(HTTPStatus.OK, {"sessions": discover_native_sessions(wt.path)})
            return True

        if (
            len(parts) == 5
            and parts[:2] == ["api", "worktrees"]
            and parts[3] == "native-sessions"
            and parts[4] == "import"
            and method == "POST"
        ):
            wt = _require_worktree(app, parts[2])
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
            return True
        return False

    def _handle_create_session(self) -> None:
        app = self._app()
        body = self._read_json_body()
        wt_id = body.get("worktree_id")
        if not isinstance(wt_id, str) or not wt_id.strip():
            raise ValidationError("worktree_id is required")
        wt = _require_worktree(app, wt_id)
        agent_type = "shell" if body.get("agent_type") is None else body.get("agent_type")
        if not isinstance(agent_type, str):
            raise ValidationError("Invalid agent_type")
        command = body.get("command")
        if command is not None and not isinstance(command, str):
            raise ValidationError("command must be a string")
        title = body.get("title")
        if title is not None and (not isinstance(title, str) or "\x00" in title):
            raise ValidationError("title must be a string without null bytes")
        env_overrides = body.get("env")
        if env_overrides is not None and not isinstance(env_overrides, dict):
            raise ValidationError("env must be an object")

        raw_mode = body.get("mode")
        if raw_mode is not None:
            if not isinstance(raw_mode, str) or raw_mode not in _VALID_SESSION_MODES:
                raise ValidationError("mode must be 'chat' or 'terminal'")

        if agent_type in CHAT_AGENT_TYPES:
            if raw_mode == SessionMode.TERMINAL.value:
                raise ValidationError("Use Chat mode for claude/codex")
            mode = SessionMode.CHAT.value
        elif agent_type in (AgentType.SHELL.value, AgentType.CUSTOM.value):
            if raw_mode == SessionMode.CHAT.value:
                raise ValidationError("Chat mode only supports claude or codex")
            mode = SessionMode.TERMINAL.value
        else:
            raise ValidationError(f"Unsupported agent_type: {agent_type}")

        permission_mode = normalize_permission_mode(body.get("permission_mode"))
        model = "" if body.get("model") is None else body.get("model")
        if not isinstance(model, str) or "\x00" in model:
            raise ValidationError("model must be a string without null bytes")
        reasoning_effort = "" if body.get("reasoning_effort") is None else body.get("reasoning_effort")
        if not isinstance(reasoning_effort, str) or "\x00" in reasoning_effort:
            raise ValidationError("reasoning_effort must be a string without null bytes")
        provider_sid = "" if body.get("provider_session_id") is None else body.get("provider_session_id")
        if not isinstance(provider_sid, str) or "\x00" in provider_sid:
            raise ValidationError("provider_session_id must be a string without null bytes")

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

    def _handle_patch_session(self, sid: str) -> None:
        app = self._app()
        existing = _require_session(app, sid)
        body = self._read_json_body()
        fields: Dict[str, Any] = {}
        if "title" in body and body["title"] is not None:
            new_title = body["title"]
            if not isinstance(new_title, str) or not new_title.strip() or "\x00" in new_title:
                raise ValidationError("title must be a non-empty string without null bytes")
            fields["title"] = new_title.strip()
            fields["title_source"] = "user"
        if "permission_mode" in body and body["permission_mode"] is not None:
            fields["permission_mode"] = normalize_permission_mode(body["permission_mode"])
        if "model" in body and body["model"] is not None:
            model_val = body["model"]
            if not isinstance(model_val, str) or "\x00" in model_val:
                raise ValidationError("model must be a string without null bytes")
            fields["model"] = model_val.strip()
        if "reasoning_effort" in body and body["reasoning_effort"] is not None:
            effort_val = body["reasoning_effort"]
            if not isinstance(effort_val, str):
                raise ValidationError("reasoning_effort must be a string")
            fields["reasoning_effort"] = validate_reasoning_effort(effort_val)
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
                with pty_live._lock:
                    pty_live.record = updated
            summary = app.summarize_session(updated)
            if fields:
                app._on_session_updated(summary)
        self._send_json(HTTPStatus.OK, {"session": summary})

    def _handle_sessions_api(self, method: str, parts: List[str], query: Dict[str, List[str]]) -> bool:
        app = self._app()
        if parts == ["api", "sessions"] and method == "GET":
            sessions = [app.summarize_session(rec) for rec in app.store.list_sessions()]
            self._send_json(HTTPStatus.OK, {"sessions": sessions})
            return True

        if parts == ["api", "sessions"] and method == "POST":
            self._handle_create_session()
            return True

        if len(parts) == 3 and parts[:2] == ["api", "sessions"] and method == "PATCH":
            self._handle_patch_session(parts[2])
            return True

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
            return True

        if len(parts) == 3 and parts[:2] == ["api", "attachments"]:
            att_id = parts[2]
            att = app.store.get_attachment(att_id)
            if att is None:
                raise NotFoundError(f"Attachment not found: {att_id}")
            if method == "GET":
                file_path = Path(att.disk_path)
                if not file_path.is_file():
                    raise NotFoundError(f"Attachment file not found: {att_id}")
                self._send_bytes(
                    file_path.read_bytes(),
                    att.media_type,
                    "private, max-age=3600",
                    [("X-Content-Type-Options", "nosniff")],
                )
                return True
            if method == "DELETE":
                app.store.delete_attachment(att_id)
                app.cleanup_attachment_file(att.disk_path)
                self._send_json(HTTPStatus.OK, {"ok": True})
                return True
            return False

        if not (len(parts) >= 4 and parts[:2] == ["api", "sessions"]):
            return False

        sid = parts[2]
        action = parts[3]

        if len(parts) == 4 and action == "attachments" and method == "POST":
            _require_session(app, sid)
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
            return True

        if len(parts) == 4 and action == "commands" and method == "GET":
            rec = _require_session(app, sid)
            refresh = _parse_bool(query.get("refresh", [None])[0], default=False)
            commands = discover_slash_commands(rec.agent_type, cwd=rec.cwd, force_refresh=refresh)
            self._send_json(HTTPStatus.OK, {"agent_type": rec.agent_type, "commands": commands})
            return True

        if len(parts) == 4 and action == "messages":
            if method == "GET":
                rec = _require_session(app, sid)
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
                return True
            if method == "POST":
                body = self._read_json_body()
                parsed_in = _parse_chat_input(body, require_non_empty=True)
                assert parsed_in is not None
                text, attachment_ids = parsed_in
                raw_perm = body.get("permission_mode")
                perm = normalize_permission_mode(raw_perm) if raw_perm is not None else None
                model_val = body.get("model")
                if model_val is not None and not isinstance(model_val, str):
                    raise ValidationError("model must be a string")
                sender_meta = _build_sender_metadata(app, body)
                user_msg, summary = app.chat_manager.send_message(
                    sid,
                    text,
                    permission_mode=perm,
                    model=model_val,
                    attachment_ids=attachment_ids,
                    extra_metadata=sender_meta,
                )
                self._send_json(HTTPStatus.ACCEPTED, {"message": user_msg.to_dict(), "session": summary})
                return True
            return False

        if len(parts) == 4 and action == "steer" and method == "POST":
            body = self._read_json_body()
            parsed_in = _parse_chat_input(body, require_non_empty=True)
            assert parsed_in is not None
            text, attachment_ids = parsed_in
            sender_meta = _build_sender_metadata(app, body)
            user_msg, summary = app.chat_manager.steer_message(
                sid,
                text,
                attachment_ids=attachment_ids,
                extra_metadata=sender_meta,
            )
            self._send_json(HTTPStatus.ACCEPTED, {"message": user_msg.to_dict(), "session": summary})
            return True

        if len(parts) == 4 and action == "rewind" and method == "POST":
            body = self._read_json_body()
            message_id = body.get("message_id")
            if not isinstance(message_id, str) or not message_id.strip():
                raise ValidationError("message_id is required")
            self._send_json(HTTPStatus.OK, app.chat_manager.rewind_session(sid, message_id.strip()))
            return True

        if len(parts) == 4 and action == "fork" and method == "POST":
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
            return True

        if len(parts) == 4 and action == "interrupt" and method == "POST":
            self._read_json_body()
            app.chat_manager.interrupt(sid)
            self._send_json(HTTPStatus.OK, {"ok": True})
            return True

        if len(parts) == 5 and action == "approvals" and method == "POST":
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
            return True

        if len(parts) == 4 and action == "input" and method == "POST":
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
            return True

        return False

    def _handle_dispatch_api(self, method: str, parts: List[str]) -> bool:
        if parts != ["api", "dispatch"] or method != "POST":
            return False
        app = self._app()
        body = self._read_json_body()

        raw_parent_sid = body.get("parent_session_id")
        if raw_parent_sid is not None and not isinstance(raw_parent_sid, str):
            raise ValidationError("parent_session_id must be a string")
        parent_sid = raw_parent_sid.strip() if isinstance(raw_parent_sid, str) else ""
        parent_rec: Optional[SessionRecord] = None
        if parent_sid:
            parent_rec = app.store.get_session(parent_sid)
            if parent_rec is None:
                parent_sid = ""

        raw_source_wt_id = body.get("source_worktree_id")
        if raw_source_wt_id is not None and not isinstance(raw_source_wt_id, str):
            raise ValidationError("source_worktree_id must be a string")
        source_wt_id = raw_source_wt_id.strip() if isinstance(raw_source_wt_id, str) else ""

        caller_wt: Optional[Worktree] = None
        if parent_rec is not None:
            caller_wt = app.store.get_worktree(parent_rec.worktree_id)
        if caller_wt is None and source_wt_id:
            caller_wt = app.store.get_worktree(source_wt_id)

        raw_repo = body.get("repo")
        if raw_repo is not None and not isinstance(raw_repo, str):
            raise ValidationError("repo must be a string")
        repo_ref = raw_repo.strip() if isinstance(raw_repo, str) else ""
        if repo_ref:
            repo = _resolve_dispatch_repo(app, repo_ref)
        elif caller_wt is not None:
            caller_repo = app.store.get_repo(caller_wt.repo_id)
            if caller_repo is None:
                raise ValidationError("Could not resolve repository from caller worktree")
            repo = caller_repo
        else:
            repos = app.store.list_repos()
            avail = ", ".join(r.name for r in repos) if repos else "(none)"
            raise ValidationError(
                f"repo is required when not dispatching from an existing session/worktree. Available repos: {avail}"
            )

        raw_prompt = body.get("prompt")
        if not isinstance(raw_prompt, str) or not raw_prompt.strip():
            raise ValidationError("prompt is required and must be a non-empty string")
        prompt = raw_prompt

        raw_wt = body.get("worktree")
        if raw_wt is not None and not isinstance(raw_wt, str):
            raise ValidationError("worktree must be a string")
        wt_ref = raw_wt.strip() if isinstance(raw_wt, str) else ""

        raw_new_wt = body.get("new_worktree")
        if raw_new_wt is not None and not isinstance(raw_new_wt, str):
            raise ValidationError("new_worktree must be a string")
        new_wt_ref = raw_new_wt.strip() if isinstance(raw_new_wt, str) else ""

        if wt_ref and new_wt_ref:
            raise ValidationError("worktree and new_worktree are mutually exclusive")

        raw_branch = body.get("branch")
        if raw_branch is not None and not isinstance(raw_branch, str):
            raise ValidationError("branch must be a string")
        raw_base = body.get("base_branch") if body.get("base_branch") is not None else body.get("base_ref")
        if raw_base is not None and not isinstance(raw_base, str):
            raise ValidationError("base_branch must be a string")
        if not new_wt_ref and (
            (isinstance(raw_branch, str) and raw_branch.strip())
            or (isinstance(raw_base, str) and raw_base.strip())
        ):
            raise ValidationError(
                "branch and base_branch can only be used with new_worktree (use worktree to target an existing branch)"
            )

        permission_mode = normalize_permission_mode(body.get("permission_mode"))

        raw_agent = body.get("agent_type")
        if raw_agent is not None:
            if not isinstance(raw_agent, str) or raw_agent not in CHAT_AGENT_TYPES:
                raise ValidationError("agent_type must be 'claude' or 'codex'")
            agent_type = raw_agent
        elif parent_rec is not None and parent_rec.agent_type in CHAT_AGENT_TYPES:
            agent_type = parent_rec.agent_type
        else:
            agent_type = AgentType.CODEX.value

        raw_model = body.get("model")
        if raw_model is not None and (not isinstance(raw_model, str) or "\x00" in raw_model):
            raise ValidationError("model must be a string without null bytes")
        raw_effort = body.get("reasoning_effort")
        if raw_effort is not None and (not isinstance(raw_effort, str) or "\x00" in raw_effort):
            raise ValidationError("reasoning_effort must be a string without null bytes")

        model = raw_model.strip() if isinstance(raw_model, str) else ""
        clean_effort = raw_effort.strip() if isinstance(raw_effort, str) else ""
        if parent_rec is not None and agent_type == parent_rec.agent_type:
            if raw_model is None:
                model = parent_rec.model
            if raw_effort is None:
                clean_effort = parent_rec.reasoning_effort
        clean_effort = validate_reasoning_effort(clean_effort)
        title = body.get("title")
        if title is not None and (not isinstance(title, str) or "\x00" in title):
            raise ValidationError("title must be a string without null bytes")
        if not resolve_binary(agent_type):
            raise ValidationError(f"Executable not found on PATH: {agent_type}")

        created_worktree: Optional[Worktree] = None
        if new_wt_ref:
            wt_branch = raw_branch.strip() if isinstance(raw_branch, str) and raw_branch.strip() else new_wt_ref
            wt_base = raw_base.strip() if isinstance(raw_base, str) and raw_base.strip() else "HEAD"
            wt_name = None if (not (isinstance(raw_branch, str) and raw_branch.strip()) and "/" in new_wt_ref) else new_wt_ref
            created = git_service.create_worktree(repo.path, wt_branch, base_ref=wt_base, name=wt_name)
            synced = app.store.sync_worktrees(repo.id, git_service.list_worktrees(repo.path))
            wt_match = next((w for w in synced if w.path == created["path"]), None)
            if wt_match is None:
                wt_match = app.store.create_worktree_record(
                    repo_id=repo.id,
                    name=created["name"],
                    path=created["path"],
                    branch=created["branch"],
                    is_main=False,
                )
            wt = wt_match
            created_worktree = wt
        else:
            if Path(repo.path).is_dir():
                try:
                    worktrees = app.store.sync_worktrees(repo.id, git_service.list_worktrees(repo.path))
                except OrcaError:
                    worktrees = app.store.list_worktrees(repo.id)
            else:
                worktrees = app.store.list_worktrees(repo.id)
            if wt_ref:
                wt = _resolve_dispatch_worktree(worktrees, repo, wt_ref)
            else:
                if not worktrees:
                    raise ValidationError(f"Repository '{repo.name}' has no worktrees")
                same_repo_caller_wt = (
                    next((w for w in worktrees if w.id == caller_wt.id), None)
                    if caller_wt is not None and caller_wt.repo_id == repo.id
                    else None
                )
                wt = same_repo_caller_wt or next((w for w in worktrees if w.is_main), worktrees[0])

        created_session_id = ""
        session_persisted = False
        try:
            chat_live = app.chat_manager.create_session(
                worktree_id=wt.id,
                cwd=wt.path,
                agent_type=agent_type,
                title=title,
                permission_mode=permission_mode,
                model=model,
                reasoning_effort=clean_effort,
                parent_session_id=parent_sid,
            )
            created_session_id = chat_live.record.id
            app.store.create_session(chat_live.record)
            session_persisted = True
            app.broadcast_sessions_changed()
            _, updated_summary = app.chat_manager.send_message(created_session_id, prompt)
        except Exception:
            if created_session_id:
                app.chat_manager.terminate_session(created_session_id)
                if session_persisted:
                    app.store.delete_session(created_session_id)
            if created_worktree is not None:
                try:
                    git_service.remove_worktree(repo.path, created_worktree.path, force=True)
                except OrcaError:
                    pass
                app.store.delete_worktree(created_worktree.id)
            if session_persisted or created_worktree is not None:
                app.broadcast_sessions_changed()
            raise

        if parent_rec is not None and parent_rec.mode == SessionMode.CHAT.value:
            dispatch_meta = {
                "child_session_id": updated_summary["id"],
                "repo_id": repo.id,
                "repo_name": repo.name,
                "worktree_id": wt.id,
                "worktree_name": wt.name,
                "branch": wt.branch,
                "agent_type": updated_summary["agent_type"],
                "model": updated_summary["model"],
                "title": updated_summary["title"],
            }
            try:
                live_parent = app.chat_manager.get(parent_rec.id)
                if live_parent is not None:
                    live_parent.append_message(
                        role="system",
                        kind="dispatch",
                        content=updated_summary["title"],
                        metadata=dispatch_meta,
                        status="done",
                    )
                else:
                    app.store.append_chat_message(
                        session_id=parent_rec.id,
                        role="system",
                        kind="dispatch",
                        content=updated_summary["title"],
                        metadata=dispatch_meta,
                        status="done",
                    )
            except (sqlite3.IntegrityError, NotFoundError):
                pass

        self._send_json(
            HTTPStatus.CREATED,
            {
                "session": updated_summary,
                "worktree": wt.to_dict(),
                "repo": repo.to_dict(),
            },
        )
        return True

    def _handle_patch_settings(self) -> None:
        app = self._app()
        body = self._read_json_body()
        updated = app.update_settings(body)
        self._send_json(HTTPStatus.OK, {"settings": updated})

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
                    "settings": app.get_settings(),
                },
            )
            return

        if parts == ["api", "settings"] and method == "PATCH":
            self._handle_patch_settings()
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
