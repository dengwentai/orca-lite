from __future__ import annotations

import hmac
import os
from pathlib import Path
import secrets
import sqlite3
from typing import Any, Callable, Dict, List, Optional, Sequence, TypeVar
from urllib.parse import urlsplit, urlunsplit

from . import __version__, git_service
from .attachments import AttachmentStore
from .chat import (
    ChatManager,
    discover_available_models,
    probe_cli_capabilities,
)
from .models import (
    CHAT_AGENT_TYPES,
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
    normalize_permission_mode,
    resolve_binary,
    validate_reasoning_effort,
)
from .pty_manager import DEFAULT_IDLE_THRESHOLD, PtyManager, detect_agents, format_pty_input
from .store import Store
from .websocket import EventHub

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

_T = TypeVar("_T")


def parse_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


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


def _resolve_unique(
    items: Sequence[_T],
    stages: Sequence[Callable[[_T], bool]],
    ambiguous: str,
    not_found: str,
    avail: str,
) -> _T:
    for predicate in stages:
        matches = [item for item in items if predicate(item)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            ids = ", ".join(f"{getattr(m, 'name', '')} ({getattr(m, 'id', '')})" for m in matches)
            raise ValidationError(f"{ambiguous}: {ids}. Available {avail}")
    raise ValidationError(f"{not_found}. Available {avail}")


def _resolve_dispatch_repo(store: Store, repo_ref: str) -> Repo:
    repos = store.list_repos()
    low = repo_ref.lower()
    avail = ", ".join(r.name for r in repos) if repos else "(none)"
    return _resolve_unique(
        repos,
        (lambda r: r.id == repo_ref, lambda r: r.name == repo_ref, lambda r: r.name.lower() == low),
        f"Ambiguous repository '{repo_ref}'",
        f"Repository not found: '{repo_ref}'",
        f"repos: {avail}",
    )


def _resolve_dispatch_worktree(worktrees: List[Worktree], repo: Repo, wt_ref: str) -> Worktree:
    low = wt_ref.lower()
    avail = ", ".join(f"{w.name} ({w.branch})" for w in worktrees) if worktrees else "(none)"
    return _resolve_unique(
        worktrees,
        (
            lambda w: w.id == wt_ref,
            lambda w: w.name == wt_ref,
            lambda w: w.branch == wt_ref,
            lambda w: w.name.lower() == low or w.branch.lower() == low,
        ),
        f"Ambiguous worktree '{wt_ref}' in '{repo.name}'",
        f"Worktree not found in '{repo.name}': '{wt_ref}'",
        f"worktrees: {avail}",
    )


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
        self.attachments = AttachmentStore(self.store, db_path)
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
            on_session_updated=self.broadcast_session_updated,
            control_env_provider=self.build_agent_control_env,
            attachments=self.attachments,
        )

    @property
    def attachments_dir(self) -> Path:
        return self.attachments.attachments_dir

    def gateway_env(self) -> Dict[str, str]:
        return inspect_gateway_env()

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
        if not self.server_url:
            return {}
        env: Dict[str, str] = {
            "ORCA_LITE_URL": self.server_url,
            "ORCA_LITE_SESSION_ID": session_id,
            "ORCA_LITE_WORKTREE_ID": worktree_id,
        }
        clean_parent = (parent_session_id or "").strip()
        if clean_parent:
            env["ORCA_LITE_PARENT_SESSION_ID"] = clean_parent
        if self.auth_required and self.auth_token:
            env["ORCA_LITE_TOKEN"] = self.auth_token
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

    def broadcast_session_updated(self, summary: Dict[str, Any]) -> None:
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

    def require_repo(self, repo_id: str) -> Repo:
        repo = self.store.get_repo(repo_id)
        if repo is None:
            raise NotFoundError(f"Repository not found: {repo_id}")
        return repo

    def require_worktree(self, wt_id: str) -> Worktree:
        wt = self.store.get_worktree(wt_id)
        if wt is None:
            raise NotFoundError(f"Worktree not found: {wt_id}")
        return wt

    def require_session(self, sid: str) -> SessionRecord:
        rec = self.store.get_session(sid)
        if rec is None or rec.aside_anchor_session_id:
            raise NotFoundError(f"Session not found: {sid}")
        return rec

    def create_attachment(
        self,
        session_id: str,
        media_type: str,
        data_base64: str,
        filename: Optional[str] = None,
    ) -> Attachment:
        return self.attachments.create_attachment(session_id, media_type, data_base64, filename=filename)

    def clone_attachment_for_session(
        self,
        source_attachment_id: str,
        target_session_id: str,
        expected_source_session_id: Optional[str] = None,
    ) -> Optional[Attachment]:
        return self.attachments.clone_attachment_for_session(
            source_attachment_id,
            target_session_id,
            expected_source_session_id=expected_source_session_id,
        )

    def cleanup_attachment_file(self, disk_path: str) -> None:
        self.attachments.cleanup_attachment_file(disk_path)

    def cleanup_session_attachments(self, session_id: str) -> None:
        self.attachments.cleanup_session_attachments(session_id)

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
            self.attachments.cleanup_worktree_attachments(worktree_id)
        self.chat_manager.terminate_for_worktree(worktree_id)
        self.pty_manager.terminate_for_worktree(worktree_id, kill_tmux=True)
        return session_ids

    def hydrate_repo(self, repo_id: str, *, include_git_status: bool = True) -> Dict[str, Any]:
        repo = self.require_repo(repo_id)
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

    def health_status(self, *, refresh: bool = False) -> Dict[str, Any]:
        return {
            "ok": True,
            "version": __version__,
            "tmux_available": bool(self.pty_manager.use_tmux),
            "detected_agents": [a.to_dict() for a in detect_agents()],
            "cli_capabilities": probe_cli_capabilities(force_refresh=refresh),
            "available_models": discover_available_models(self.store, force_refresh=refresh),
            "gateway_env": self.gateway_env(),
        }

    def list_repos(self, *, include_git_status: bool = True) -> List[Dict[str, Any]]:
        return [
            self.hydrate_repo(r.id, include_git_status=include_git_status)
            for r in self.store.list_repos()
        ]

    def add_repo(
        self,
        path: str,
        *,
        init: bool = False,
        default_branch: str = "main",
    ) -> Dict[str, Any]:
        if init:
            git_service.init_repo(path, default_branch=default_branch)
        info = git_service.inspect_repo(path)
        repo = self.store.upsert_repo(info["name"], info["path"], info["default_branch"])
        live_wts = git_service.list_worktrees(repo.path)
        self.store.sync_worktrees(repo.id, live_wts)
        self.broadcast_sessions_changed()
        return self.hydrate_repo(repo.id)

    def delete_repo(self, repo_id: str) -> None:
        self.require_repo(repo_id)
        for wt in self.store.list_worktrees(repo_id):
            self.terminate_worktree_sessions(wt.id, cleanup_attachments=False)
        self.attachments.cleanup_repo_attachments(repo_id)
        self.store.delete_repo(repo_id)
        self.broadcast_sessions_changed()

    def create_worktree(
        self,
        repo: Repo,
        branch: str,
        *,
        base_ref: str = "HEAD",
        name: Optional[str] = None,
    ) -> Dict[str, Any]:
        created = git_service.create_worktree(repo.path, branch, base_ref=base_ref, name=name)
        wt = self.store.create_worktree_record(
            repo_id=repo.id,
            name=created["name"],
            path=created["path"],
            branch=created["branch"],
            is_main=False,
        )
        wt_dict = wt.to_dict()
        wt_dict["dirty_count"] = 0
        wt_dict["sessions"] = []
        self.broadcast_sessions_changed()
        return wt_dict

    def delete_worktree(self, wt_id: str, *, force: bool = False) -> None:
        wt = self.require_worktree(wt_id)
        if wt.is_main:
            raise ValidationError("Cannot remove the main worktree")
        repo = self.require_repo(wt.repo_id)
        if not force and Path(wt.path).is_dir():
            if git_service.get_status(wt.path)["files"]:
                raise ValidationError("Worktree has uncommitted changes; pass force=true to remove")
        wt_session_ids = self.terminate_worktree_sessions(wt.id, cleanup_attachments=False)
        git_service.remove_worktree(repo.path, wt.path, force=force)
        self.attachments.cleanup_attachments(wt_session_ids)
        self.store.delete_worktree(wt.id)
        self.broadcast_sessions_changed()

    def import_native_session(
        self,
        wt: Worktree,
        *,
        agent_type: str,
        provider_session_id: str,
        title: Optional[str] = None,
    ) -> Dict[str, Any]:
        imported = self.chat_manager.import_native_session(
            worktree=wt,
            agent_type=agent_type,
            provider_session_id=provider_session_id,
            title=title,
        )
        self.broadcast_sessions_changed()
        return imported.summary()

    def list_sessions(self) -> List[Dict[str, Any]]:
        return [self.summarize_session(rec) for rec in self.store.list_sessions()]

    def create_session(
        self,
        *,
        worktree_id: str,
        agent_type: str,
        command: Optional[str],
        title: Optional[str],
        env_overrides: Optional[Dict[str, Any]],
        raw_mode: Optional[str],
        permission_mode: str,
        model: str,
        reasoning_effort: str,
        provider_session_id: str,
        raw_cols: Any = None,
        raw_rows: Any = None,
    ) -> Dict[str, Any]:
        wt = self.require_worktree(worktree_id)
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

        if mode == SessionMode.CHAT.value:
            chat_live = self.chat_manager.create_session(
                worktree_id=wt.id,
                cwd=wt.path,
                agent_type=agent_type,
                title=title,
                permission_mode=permission_mode,
                model=model,
                reasoning_effort=reasoning_effort,
                provider_session_id=provider_session_id,
                env_overrides=env_overrides,
            )
            try:
                self.store.create_session(chat_live.record)
            except Exception:
                self.chat_manager.terminate_session(chat_live.record.id)
                raise
            self.broadcast_sessions_changed()
            return chat_live.summary()

        cols = 120 if raw_cols is None else raw_cols
        rows = 36 if raw_rows is None else raw_rows
        if isinstance(cols, bool) or isinstance(rows, bool) or not isinstance(cols, int) or not isinstance(rows, int):
            raise ValidationError("cols and rows must be integers")

        live = self.pty_manager.create_session(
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
            self.store.create_session(live.record)
        except Exception:
            self.pty_manager.terminate_session(live.record.id, kill_tmux=True)
            raise
        self.broadcast_sessions_changed()
        return live.summary()

    def update_session(self, existing: SessionRecord, fields: Dict[str, Any]) -> Dict[str, Any]:
        sid = existing.id
        if existing.mode == SessionMode.CHAT.value:
            chat_live = self.chat_manager.get_or_load(sid) if fields else self.chat_manager.get(sid)
            if chat_live is not None:
                return chat_live.update_settings(**fields) if fields else chat_live.summary()
            return self.summarize_session(existing)

        pty_live = self.pty_manager.get(sid)
        if fields.get("archived") is True and pty_live is not None:
            if pty_live.summary().get("status") in (
                SessionStatus.RUNNING.value,
                SessionStatus.NEEDS_INPUT.value,
            ):
                raise ConflictError("Stop the active session before archiving")
        updated = self.store.update_session(sid, **fields) if fields else existing
        if updated is None:
            raise NotFoundError(f"Session not found: {sid}")
        if pty_live is not None:
            pty_live.update_record(updated)
        summary = self.summarize_session(updated)
        if fields:
            self.broadcast_session_updated(summary)
        return summary

    def delete_session(self, sid: str, *, kill_tmux: bool = True) -> None:
        db_rec = self.store.get_session(sid)
        if db_rec is not None and db_rec.aside_anchor_session_id:
            raise NotFoundError(f"Session not found: {sid}")
        existed_live = (
            self.pty_manager.get(sid) is not None or self.chat_manager.get(sid) is not None
        )
        if db_rec is None and not existed_live:
            raise NotFoundError(f"Session not found: {sid}")
        self.chat_manager.terminate_session(sid)
        self.pty_manager.terminate_session(
            sid,
            kill_tmux=kill_tmux,
            tmux_session=db_rec.tmux_session if db_rec is not None else None,
        )
        self.attachments.cleanup_session_attachments(sid)
        self.store.delete_session(sid)
        self.broadcast_sessions_changed()

    def get_session_messages_snapshot(self, sid: str) -> Dict[str, Any]:
        rec = self.require_session(sid)
        live_chat = self.chat_manager.get(sid)
        messages = [m.to_dict() for m in self.store.list_chat_messages(sid)]
        pending = live_chat.pending_approvals_list() if live_chat is not None else []
        context_usage = live_chat.context_usage_snapshot() if live_chat is not None else None
        todos = live_chat.todos_snapshot() if live_chat is not None else []
        activity = live_chat.activity_snapshot() if live_chat is not None else ""
        queue = live_chat.queue_snapshot() if live_chat is not None else {"items": [], "paused": False}
        return {
            "session": self.summarize_session(rec),
            "messages": messages,
            "pending_approvals": pending,
            "context_usage": context_usage,
            "todos": todos,
            "activity": activity,
            "queue": queue,
            "asides": self.chat_manager.asides.list_asides_serialized(sid),
        }

    def fork_session(
        self,
        sid: str,
        *,
        turn_message_id: Optional[str] = None,
        title: Optional[str] = None,
    ) -> Dict[str, Any]:
        result = self.chat_manager.fork_session(
            sid,
            turn_message_id=turn_message_id,
            title=title,
        )
        self.broadcast_sessions_changed()
        return result

    def send_pty_input(self, sid: str, text: str, *, submit: bool = False) -> None:
        if self.pty_manager.get(sid) is None:
            rec = self.store.get_session(sid)
            if rec is not None:
                self.pty_manager.reattach_session(rec)
        payload = format_pty_input(text, submit=submit)
        self.pty_manager.write_input(sid, payload)

    def build_sender_metadata(self, from_session_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not from_session_id:
            return None
        from_sid = from_session_id.strip()
        if not from_sid:
            return None
        from_rec = self.store.get_session(from_sid)
        from_title = from_rec.title if from_rec is not None else ""
        return {
            "source": "orca-ctl",
            "from_session_id": from_sid,
            "from_session_title": from_title,
        }

    def record_cross_session_link(
        self,
        from_session_id: Optional[str],
        target_session_id: str,
        *,
        action: str = "sent",
        target_summary: Optional[Dict[str, Any]] = None,
        worktree: Optional[Worktree] = None,
        repo: Optional[Repo] = None,
    ) -> None:
        from_sid = (from_session_id or "").strip()
        if not from_sid or from_sid == target_session_id:
            return
        sender_rec = self.store.get_session(from_sid)
        if sender_rec is None or sender_rec.mode != SessionMode.CHAT.value:
            return
        target_rec = self.store.get_session(target_session_id)
        if target_rec is None and target_summary is None:
            return
        resolved_wt = worktree
        if resolved_wt is None and target_rec is not None:
            resolved_wt = self.store.get_worktree(target_rec.worktree_id)
        resolved_repo = repo
        if resolved_repo is None and resolved_wt is not None:
            resolved_repo = self.store.get_repo(resolved_wt.repo_id)
        summary_id = str((target_summary or {}).get("id") or (target_rec.id if target_rec else target_session_id))
        summary_agent = str(
            (target_summary or {}).get("agent_type") or (target_rec.agent_type if target_rec else "")
        )
        summary_model = str((target_summary or {}).get("model") or (target_rec.model if target_rec else ""))
        summary_title = str((target_summary or {}).get("title") or (target_rec.title if target_rec else ""))
        link_meta = {
            "action": action,
            "child_session_id": summary_id,
            "repo_id": resolved_repo.id if resolved_repo is not None else "",
            "repo_name": resolved_repo.name if resolved_repo is not None else "",
            "worktree_id": resolved_wt.id if resolved_wt is not None else "",
            "worktree_name": resolved_wt.name if resolved_wt is not None else "",
            "branch": resolved_wt.branch if resolved_wt is not None else "",
            "agent_type": summary_agent,
            "model": summary_model,
            "title": summary_title,
        }
        try:
            live_sender = self.chat_manager.get(sender_rec.id)
            if live_sender is not None:
                live_sender.append_message(
                    role="system",
                    kind="dispatch",
                    content=summary_title,
                    metadata=link_meta,
                    status="done",
                )
            else:
                self.store.append_chat_message(
                    session_id=sender_rec.id,
                    role="system",
                    kind="dispatch",
                    content=summary_title,
                    metadata=link_meta,
                    status="done",
                )
        except (sqlite3.IntegrityError, NotFoundError):
            pass

    def dispatch_session(
        self,
        *,
        parent_session_id: str,
        source_worktree_id: str,
        repo_ref: str,
        prompt: str,
        wt_ref: str,
        new_wt_ref: str,
        raw_branch: Optional[str],
        raw_base: Optional[str],
        raw_permission_mode: Any,
        raw_agent: Any,
        raw_model: Optional[str],
        raw_effort: Optional[str],
        title: Optional[str],
    ) -> Dict[str, Any]:
        parent_sid = parent_session_id
        parent_rec: Optional[SessionRecord] = None
        if parent_sid:
            parent_rec = self.store.get_session(parent_sid)
            if parent_rec is None:
                parent_sid = ""

        caller_wt: Optional[Worktree] = None
        if parent_rec is not None:
            caller_wt = self.store.get_worktree(parent_rec.worktree_id)
        if caller_wt is None and source_worktree_id:
            caller_wt = self.store.get_worktree(source_worktree_id)

        if repo_ref:
            repo = _resolve_dispatch_repo(self.store, repo_ref)
        elif caller_wt is not None:
            caller_repo = self.store.get_repo(caller_wt.repo_id)
            if caller_repo is None:
                raise ValidationError("Could not resolve repository from caller worktree")
            repo = caller_repo
        else:
            repos = self.store.list_repos()
            avail = ", ".join(r.name for r in repos) if repos else "(none)"
            raise ValidationError(
                f"repo is required when not dispatching from an existing session/worktree. Available repos: {avail}"
            )

        if wt_ref and new_wt_ref:
            raise ValidationError("worktree and new_worktree are mutually exclusive")

        if not new_wt_ref and (
            (raw_branch is not None and raw_branch.strip())
            or (raw_base is not None and raw_base.strip())
        ):
            raise ValidationError(
                "branch and base_branch can only be used with new_worktree (use worktree to target an existing branch)"
            )

        permission_mode = normalize_permission_mode(raw_permission_mode)

        if raw_agent is not None:
            if not isinstance(raw_agent, str) or raw_agent not in CHAT_AGENT_TYPES:
                raise ValidationError("agent_type must be 'claude' or 'codex'")
            agent_type = raw_agent
        elif parent_rec is not None and parent_rec.agent_type in CHAT_AGENT_TYPES:
            agent_type = parent_rec.agent_type
        else:
            agent_type = AgentType.CODEX.value

        model = raw_model.strip() if raw_model is not None else ""
        clean_effort = raw_effort.strip() if raw_effort is not None else ""
        if parent_rec is not None and agent_type == parent_rec.agent_type:
            if raw_model is None:
                model = parent_rec.model
            if raw_effort is None:
                clean_effort = parent_rec.reasoning_effort
        clean_effort = validate_reasoning_effort(clean_effort)
        if not resolve_binary(agent_type):
            raise ValidationError(f"Executable not found on PATH: {agent_type}")

        created_worktree: Optional[Worktree] = None
        if new_wt_ref:
            wt_branch = raw_branch.strip() if raw_branch and raw_branch.strip() else new_wt_ref
            wt_base = raw_base.strip() if raw_base and raw_base.strip() else "HEAD"
            wt_name = None if (not (raw_branch and raw_branch.strip()) and "/" in new_wt_ref) else new_wt_ref
            created = git_service.create_worktree(repo.path, wt_branch, base_ref=wt_base, name=wt_name)
            synced = self.store.sync_worktrees(repo.id, git_service.list_worktrees(repo.path))
            wt_match = next((w for w in synced if w.path == created["path"]), None)
            if wt_match is None:
                wt_match = self.store.create_worktree_record(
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
                    worktrees = self.store.sync_worktrees(repo.id, git_service.list_worktrees(repo.path))
                except OrcaError:
                    worktrees = self.store.list_worktrees(repo.id)
            else:
                worktrees = self.store.list_worktrees(repo.id)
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
            chat_live = self.chat_manager.create_session(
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
            self.store.create_session(chat_live.record)
            session_persisted = True
            self.broadcast_sessions_changed()
            _, updated_summary = self.chat_manager.send_message(created_session_id, prompt)
        except Exception:
            if created_session_id:
                self.chat_manager.terminate_session(created_session_id)
                if session_persisted:
                    self.store.delete_session(created_session_id)
            if created_worktree is not None:
                try:
                    git_service.remove_worktree(repo.path, created_worktree.path, force=True)
                except OrcaError:
                    pass
                self.store.delete_worktree(created_worktree.id)
            if session_persisted or created_worktree is not None:
                self.broadcast_sessions_changed()
            raise

        if parent_rec is not None:
            self.record_cross_session_link(
                parent_rec.id,
                updated_summary["id"],
                action="dispatched",
                target_summary=updated_summary,
                worktree=wt,
                repo=repo,
            )

        return {
            "session": updated_summary,
            "worktree": wt.to_dict(),
            "repo": repo.to_dict(),
        }

    def close(self) -> None:
        self.event_hub.close_all()
        self.chat_manager.shutdown_all()
        self.pty_manager.shutdown_all()
        self.store.close()
        self.attachments.close()
