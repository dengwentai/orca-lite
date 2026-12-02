from __future__ import annotations

import json
import os
import threading
from typing import Any, Dict, List, Optional, Set, Tuple

from ..models import (
    AgentType,
    Attachment,
    ChatMessage,
    ConflictError,
    NotFoundError,
    PendingApproval,
    PermissionMode,
    SessionMode,
    SessionRecord,
    SessionStatus,
    ValidationError,
    Worktree,
    redact_env_overrides,
    resolve_binary,
    utc_now_iso,
)
from ..store import Store
from ..websocket import WebSocketConnection
from .claude_adapter import ClaudeStreamAdapter
from .codex_adapter import CodexAppServerAdapter, CodexExecAdapter
from .common import (
    _AppServerUnavailableError,
    _BaseChatAdapter,
    _CHAT_AGENT_TYPES,
    _VALID_EFFORT_RE,
    _VALID_PERMISSION_MODES,
    SessionUpdatedCallback,
    StatusCallback,
    _new_id,
    _validate_env_overrides,
    derive_session_title,
)
from .discovery import load_native_transcript

_CODEX_MID_REWIND_ERROR = (
    "Cannot rewind Codex mid-conversation without a valid turn anchor "
    "(or rewind to the first message to restart)"
)
_MAX_ATTACHMENTS_PER_MESSAGE = 6
_MAX_TOTAL_ATTACHMENT_BYTES = 25 * 1024 * 1024


class ChatSession:
    def __init__(
        self,
        record: SessionRecord,
        store: Store,
        on_status_change: Optional[StatusCallback] = None,
        on_session_updated: Optional[SessionUpdatedCallback] = None,
        env_overrides: Optional[Dict[str, str]] = None,
    ) -> None:
        self.record = record
        self.store = store
        self.status = SessionStatus.IDLE
        self.exit_code: Optional[int] = None
        self._env_overrides = dict(env_overrides or {})
        self._on_status_change = on_status_change
        self._on_session_updated = on_session_updated
        self._lock = threading.Lock()
        self._adapter_lifecycle_lock = threading.Lock()
        self._broadcast_lock = threading.Lock()
        self._subscribers: Set[WebSocketConnection] = set()
        self._pending_approvals: Dict[str, PendingApproval] = {}
        self._adapter: Optional[_BaseChatAdapter] = None
        self._use_codex_exec_fallback = False
        self._resume_at_uuid: Optional[str] = None

    def set_resume_at_uuid(self, value: Optional[str]) -> None:
        with self._lock:
            self._resume_at_uuid = value.strip() if isinstance(value, str) and value.strip() else None

    def consume_resume_at_uuid(self) -> Optional[str]:
        with self._lock:
            val = self._resume_at_uuid
            self._resume_at_uuid = None
            return val

    def summary(self) -> Dict[str, Any]:
        with self._lock:
            data = self.record.to_dict()
            data["status"] = self.status.value
            data["exit_code"] = self.exit_code
            data["pid"] = None
            data["pending_approval_count"] = len(self._pending_approvals)
            return data

    def pending_approvals_list(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [a.to_dict() for a in self._pending_approvals.values()]

    def snapshot_payload(self) -> Dict[str, Any]:
        messages = [m.to_dict() for m in self.store.list_chat_messages(self.record.id)]
        return {
            "type": "snapshot",
            "session": self.summary(),
            "messages": messages,
            "pending_approvals": self.pending_approvals_list(),
        }

    def subscribe(self, ws: WebSocketConnection) -> None:
        with self._broadcast_lock:
            payload = self.snapshot_payload()
            with self._lock:
                if self.status != SessionStatus.EXITED:
                    self._subscribers.add(ws)
            ok = ws.send_json(payload)
            if not ok:
                with self._lock:
                    self._subscribers.discard(ws)

    def unsubscribe(self, ws: WebSocketConnection) -> None:
        with self._lock:
            self._subscribers.discard(ws)

    def _broadcast(self, payload: Dict[str, Any]) -> None:
        with self._broadcast_lock:
            with self._lock:
                targets = list(self._subscribers)
            dead: Set[WebSocketConnection] = set()
            for ws in targets:
                if not ws.send_json(payload):
                    dead.add(ws)
            if dead:
                with self._lock:
                    self._subscribers.difference_update(dead)

    def _close_subscribers(self, code: int = 1000) -> None:
        with self._lock:
            targets = list(self._subscribers)
            self._subscribers.clear()
        for ws in targets:
            ws.close(code)

    def set_status(self, new_status: SessionStatus, exit_code: Optional[int] = None) -> None:
        changed = False
        with self._lock:
            if self.status == SessionStatus.EXITED and new_status != SessionStatus.EXITED:
                return
            if self.status != new_status or self.exit_code != exit_code:
                self.status = new_status
                self.exit_code = exit_code
                changed = True
            sid = self.record.id
            wt_id = self.record.worktree_id
        if changed:
            self._broadcast({"type": "status", "status": new_status.value, "exit_code": exit_code})
            if self._on_status_change is not None:
                self._on_status_change(sid, wt_id, new_status, exit_code)

    def update_record_fields(self, *, broadcast: bool = True, **fields: Any) -> SessionRecord:
        updated = self.store.update_session(self.record.id, **fields)
        if updated is None:
            raise NotFoundError(f"Session not found: {self.record.id}")
        with self._lock:
            self.record = updated
        if broadcast:
            summary = self.summary()
            self._broadcast({"type": "session_updated", "session": summary})
            if self._on_session_updated is not None:
                self._on_session_updated(summary)
        return updated

    def update_title(self, title: str, source: str) -> None:
        self.update_record_fields(title=title, title_source=source)

    def update_provider_metadata(
        self,
        provider_session_id: Optional[str] = None,
        resolved_model: Optional[str] = None,
    ) -> None:
        fields: Dict[str, Any] = {}
        with self._lock:
            if provider_session_id and provider_session_id != self.record.provider_session_id:
                fields["provider_session_id"] = provider_session_id
            if resolved_model and resolved_model != self.record.resolved_model:
                fields["resolved_model"] = resolved_model
        if fields:
            self.update_record_fields(**fields)

    def _apply_settings_unlocked(self, fields: Dict[str, Any]) -> None:
        if not fields:
            return
        with self._lock:
            rec = self.record
            settings_changed = (
                ("permission_mode" in fields and fields["permission_mode"] != rec.permission_mode)
                or ("model" in fields and fields["model"] != rec.model)
                or ("reasoning_effort" in fields and fields["reasoning_effort"] != rec.reasoning_effort)
            )
            is_idle = self.status == SessionStatus.IDLE
        self.update_record_fields(**fields)
        if settings_changed and is_idle:
            self._stop_adapter_unlocked()
            self.clear_pending_approvals()
            if self.status != SessionStatus.EXITED:
                self.set_status(SessionStatus.IDLE)

    def update_settings(self, **fields: Any) -> Dict[str, Any]:
        with self._adapter_lifecycle_lock:
            self._apply_settings_unlocked(fields)
            return self.summary()

    def append_message(
        self,
        role: str,
        kind: str,
        content: str,
        metadata: Optional[Dict[str, Any]] = None,
        status: str = "done",
    ) -> ChatMessage:
        msg = self.store.append_chat_message(
            session_id=self.record.id,
            role=role,
            kind=kind,
            content=content,
            metadata=metadata,
            status=status,
        )
        refreshed = self.store.get_session(self.record.id)
        if refreshed is not None:
            with self._lock:
                self.record = refreshed
        self._broadcast({"type": "message_added", "message": msg.to_dict()})
        return msg

    def emit_message_delta(self, msg_id: str, field: str, delta: str, full_content: str) -> None:
        self.store.update_chat_message(msg_id, content=full_content)
        self._broadcast({"type": "message_delta", "message_id": msg_id, "field": field, "delta": delta})

    def update_message(
        self,
        msg_id: str,
        content: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        status: Optional[str] = None,
    ) -> Optional[ChatMessage]:
        updated = self.store.update_chat_message(msg_id, content=content, metadata=metadata, status=status)
        if updated is not None:
            self._broadcast({"type": "message_updated", "message": updated.to_dict()})
        return updated

    def register_approval(self, approval: PendingApproval) -> None:
        with self._lock:
            self._pending_approvals[approval.request_id] = approval
        self._broadcast({"type": "approval_request", "approval": approval.to_dict()})
        self.set_status(SessionStatus.NEEDS_INPUT)

    def clear_pending_approvals(self) -> None:
        with self._lock:
            remaining = list(self._pending_approvals.keys())
            self._pending_approvals.clear()
        for req_id in remaining:
            self._broadcast({"type": "approval_resolved", "request_id": req_id, "decision": "expired"})

    def _ensure_adapter_unlocked(self) -> _BaseChatAdapter:
        with self._lock:
            if self.status == SessionStatus.EXITED:
                raise ConflictError("Chat session has been terminated")
            existing = self._adapter
            agent_type = self.record.agent_type
            use_fallback = self._use_codex_exec_fallback
        if existing is not None and existing.is_alive():
            return existing
        if existing is not None:
            with self._lock:
                if self._adapter is existing:
                    self._adapter = None
            existing.stop()

        spawned: Optional[_BaseChatAdapter] = None
        if agent_type == AgentType.CLAUDE.value:
            candidate = ClaudeStreamAdapter(self, env_overrides=self._env_overrides)
            candidate.start()
            spawned = candidate
        elif agent_type == AgentType.CODEX.value:
            if not use_fallback:
                primary = CodexAppServerAdapter(self, env_overrides=self._env_overrides)
                try:
                    primary.start()
                    spawned = primary
                except _AppServerUnavailableError:
                    with self._lock:
                        self._use_codex_exec_fallback = True
            if spawned is None:
                fallback = CodexExecAdapter(self, env_overrides=self._env_overrides)
                fallback.start()
                spawned = fallback
        else:
            raise ValidationError(f"Unsupported chat agent_type: {agent_type}")

        with self._lock:
            if self.status == SessionStatus.EXITED:
                terminated = True
            else:
                terminated = False
                self._adapter = spawned
        if terminated:
            spawned.stop()
            raise ConflictError("Chat session has been terminated")
        return spawned

    def _ensure_adapter(self) -> _BaseChatAdapter:
        with self._adapter_lifecycle_lock:
            return self._ensure_adapter_unlocked()

    def _resolve_attachments(self, attachment_ids: Optional[List[str]]) -> List[Attachment]:
        if not attachment_ids:
            return []
        if not isinstance(attachment_ids, list):
            raise ValidationError("attachment_ids must be a list")
        if len(attachment_ids) > _MAX_ATTACHMENTS_PER_MESSAGE:
            raise ValidationError(f"At most {_MAX_ATTACHMENTS_PER_MESSAGE} attachments are allowed per message")
        resolved: List[Attachment] = []
        seen: Set[str] = set()
        total_bytes = 0
        for raw_id in attachment_ids:
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise ValidationError("attachment_ids must contain non-empty strings")
            att_id = raw_id.strip()
            if att_id in seen:
                continue
            seen.add(att_id)
            att = self.store.get_attachment(att_id)
            if att is None:
                raise NotFoundError(f"Attachment not found: {att_id}")
            if att.session_id != self.record.id:
                raise ValidationError(f"Attachment {att_id} does not belong to this session")
            if not os.path.isfile(att.disk_path):
                raise ValidationError(f"Attachment file missing on disk: {att_id}")
            try:
                disk_size = os.path.getsize(att.disk_path)
            except OSError as exc:
                raise ValidationError(f"Attachment file unreadable: {att_id}") from exc
            total_bytes += max(att.size, disk_size)
            if total_bytes > _MAX_TOTAL_ATTACHMENT_BYTES:
                raise ValidationError("Total attachment size exceeds maximum of 25MB per message")
            resolved.append(att)
        return resolved

    def send_user_message(
        self,
        text: str,
        attachment_ids: Optional[List[str]] = None,
        setting_updates: Optional[Dict[str, Any]] = None,
    ) -> ChatMessage:
        cleaned = text.strip()
        if not cleaned and not attachment_ids:
            raise ValidationError("Message text or attachments are required")
        with self._adapter_lifecycle_lock:
            with self._lock:
                if self.status == SessionStatus.EXITED:
                    raise ConflictError("Chat session has been terminated")
                if self.status in (SessionStatus.RUNNING, SessionStatus.NEEDS_INPUT):
                    raise ConflictError("A turn is already in progress; steer or stop it first")
                needs_auto_title = self.record.title_source == "default"

            resolved_attachments = self._resolve_attachments(attachment_ids)
            if not cleaned and not resolved_attachments:
                raise ValidationError("Message text or attachments are required")

            if setting_updates:
                self._apply_settings_unlocked(setting_updates)

            msg_meta: Dict[str, Any] = {}
            if resolved_attachments:
                msg_meta["attachments"] = [att.to_public_dict() for att in resolved_attachments]

            user_msg = self.store.append_chat_message(
                session_id=self.record.id,
                role="user",
                kind="text",
                content=text,
                metadata=msg_meta,
                status="done",
            )
            self.set_status(SessionStatus.RUNNING)
            try:
                adapter = self._ensure_adapter_unlocked()
                adapter.send_user_message(
                    text,
                    user_msg_id=user_msg.id,
                    attachments=resolved_attachments,
                )
            except Exception:
                self.store.delete_chat_message(user_msg.id)
                self.set_status(SessionStatus.IDLE)
                raise

            refreshed = self.store.get_session(self.record.id)
            if refreshed is not None:
                with self._lock:
                    self.record = refreshed
            if needs_auto_title:
                self.update_title(derive_session_title(cleaned, resolved_attachments), source="auto")
            final_msg = self.store.get_chat_message(user_msg.id) or user_msg
            self._broadcast({"type": "message_added", "message": final_msg.to_dict()})
            return final_msg

    def steer_message(
        self,
        text: str,
        attachment_ids: Optional[List[str]] = None,
    ) -> ChatMessage:
        cleaned = text.strip()
        if not cleaned and not attachment_ids:
            raise ValidationError("Message text or attachments are required")
        with self._adapter_lifecycle_lock:
            with self._lock:
                if self.status == SessionStatus.EXITED:
                    raise ConflictError("Chat session has been terminated")
                if self.status != SessionStatus.RUNNING:
                    raise ConflictError("Session is not running; send a normal message instead")
                adapter = self._adapter
            if adapter is None:
                raise ConflictError("Session is not running; send a normal message instead")
            resolved_attachments = self._resolve_attachments(attachment_ids)
            if not cleaned and not resolved_attachments:
                raise ValidationError("Message text or attachments are required")
            adapter.validate_steer()
            msg_meta: Dict[str, Any] = {"steered": True}
            if resolved_attachments:
                msg_meta["attachments"] = [att.to_public_dict() for att in resolved_attachments]
            user_msg = self.store.append_chat_message(
                session_id=self.record.id,
                role="user",
                kind="text",
                content=text,
                metadata=msg_meta,
                status="done",
            )
            try:
                adapter.steer(text, attachments=resolved_attachments)
            except Exception:
                self.store.delete_chat_message(user_msg.id)
                raise
            refreshed = self.store.get_session(self.record.id)
            if refreshed is not None:
                with self._lock:
                    self.record = refreshed
            self._broadcast({"type": "message_added", "message": user_msg.to_dict()})
            return user_msg

    def _stop_adapter_unlocked(self) -> None:
        with self._lock:
            adapter = self._adapter
            self._adapter = None
        if adapter is not None:
            adapter.stop()

    def _rewind_codex_unlocked(self, target: ChatMessage, is_first_user_turn: bool) -> None:
        target_turn_id = str(target.metadata.get("turn_id") or "").strip()
        with self._lock:
            existing = self._adapter
            provider_sid = self.record.provider_session_id
            use_exec_fallback = self._use_codex_exec_fallback

        if not is_first_user_turn and (not target_turn_id or use_exec_fallback):
            raise ValidationError(_CODEX_MID_REWIND_ERROR)

        reverted = False
        if target_turn_id and not use_exec_fallback:
            if existing is not None and existing.is_alive():
                try:
                    reverted = existing.rewind(target_turn_id)
                except (_AppServerUnavailableError, ValidationError):
                    reverted = False
            elif provider_sid:
                self._stop_adapter_unlocked()
                candidate = CodexAppServerAdapter(self, env_overrides=self._env_overrides)
                try:
                    candidate.start(allow_new_fallback=False)
                    reverted = candidate.rewind(target_turn_id)
                    if reverted:
                        with self._lock:
                            self._adapter = candidate
                    else:
                        candidate.stop()
                except (_AppServerUnavailableError, ValidationError):
                    candidate.stop()
                    reverted = False

        if not reverted:
            if not is_first_user_turn:
                raise ValidationError(_CODEX_MID_REWIND_ERROR)
            self._stop_adapter_unlocked()
            if self.record.provider_session_id:
                self.update_record_fields(broadcast=False, provider_session_id="")

    def _rewind_claude_unlocked(
        self,
        is_first_user_turn: bool,
        prev_assistant_uuid: Optional[str],
    ) -> None:
        with self._lock:
            adapter = self._adapter
            self._adapter = None
        resume_uuid = None if is_first_user_turn else prev_assistant_uuid
        if adapter is not None:
            if not adapter.rewind(resume_uuid):
                adapter.stop()
                self.set_resume_at_uuid(resume_uuid)
        else:
            self.set_resume_at_uuid(resume_uuid)
        if is_first_user_turn or not prev_assistant_uuid:
            self.set_resume_at_uuid(None)
            if self.record.provider_session_id:
                self.update_record_fields(broadcast=False, provider_session_id="")

    def rewind_to_message(self, message_id: str) -> Dict[str, Any]:
        clean_id = message_id.strip() if isinstance(message_id, str) else ""
        if not clean_id:
            raise ValidationError("message_id is required")
        with self._adapter_lifecycle_lock:
            with self._lock:
                if self.status == SessionStatus.EXITED:
                    raise ConflictError("Chat session has been terminated")
                if self.status in (SessionStatus.RUNNING, SessionStatus.NEEDS_INPUT):
                    raise ConflictError("Stop the active turn before rewinding")
                agent_type = self.record.agent_type

            target = self.store.get_chat_message(clean_id)
            if target is None or target.session_id != self.record.id:
                raise NotFoundError(f"Message not found: {clean_id}")
            if target.role != "user":
                raise ValidationError("Can only rewind to a user message")

            all_msgs = self.store.list_chat_messages(self.record.id)
            prior_msgs = [m for m in all_msgs if m.seq < target.seq]
            is_first_user_turn = not any(m.role == "user" for m in prior_msgs)
            prev_assistant_uuid: Optional[str] = None
            for msg in reversed(prior_msgs):
                if msg.role == "assistant":
                    raw_uuid = msg.metadata.get("provider_uuid")
                    if isinstance(raw_uuid, str) and raw_uuid.strip():
                        prev_assistant_uuid = raw_uuid.strip()
                        break

            if agent_type == AgentType.CODEX.value:
                self._rewind_codex_unlocked(target, is_first_user_turn)
            else:
                self._rewind_claude_unlocked(is_first_user_turn, prev_assistant_uuid)

            self.store.delete_chat_messages_from_seq(self.record.id, target.seq)
            refreshed = self.store.get_session(self.record.id)
            if refreshed is not None:
                with self._lock:
                    self.record = refreshed
            self.clear_pending_approvals()
            self.set_status(SessionStatus.IDLE)
            snap = self.snapshot_payload()
            self._broadcast(snap)

        if self._on_session_updated is not None:
            self._on_session_updated(snap["session"])
        return {
            "ok": True,
            "rewound_text": target.content,
            "session": snap["session"],
            "messages": snap["messages"],
        }

    def resolve_approval(self, request_id: str, decision: str, message: str = "") -> None:
        if decision not in ("allow", "allow_session", "deny"):
            raise ValidationError("decision must be 'allow', 'allow_session', or 'deny'")
        with self._lock:
            approval = self._pending_approvals.get(request_id)
            adapter = self._adapter
        if approval is None:
            raise NotFoundError(f"Pending approval not found: {request_id}")
        if adapter is None:
            raise ValidationError("Chat adapter is not active")

        adapter.resolve_approval(request_id, decision, message=message)
        with self._lock:
            self._pending_approvals.pop(request_id, None)
            still_pending = bool(self._pending_approvals)
        self._broadcast({"type": "approval_resolved", "request_id": request_id, "decision": decision})
        if not still_pending:
            self.set_status(SessionStatus.RUNNING)

    def interrupt(self) -> None:
        with self._lock:
            adapter = self._adapter
            pending_ids = list(self._pending_approvals.keys())
            self._pending_approvals.clear()
            was_needs_input = self.status == SessionStatus.NEEDS_INPUT
        for req_id in pending_ids:
            if adapter is not None:
                try:
                    adapter.resolve_approval(req_id, "deny", message="Interrupted by user")
                except Exception:
                    pass
            self._broadcast({"type": "approval_resolved", "request_id": req_id, "decision": "deny"})
        if adapter is not None:
            adapter.interrupt()
        if was_needs_input:
            with self._lock:
                still_needs_input = self.status == SessionStatus.NEEDS_INPUT
            if still_needs_input:
                self.set_status(
                    SessionStatus.RUNNING
                    if adapter is not None and adapter.is_alive()
                    else SessionStatus.IDLE
                )

    def pause_adapter(self) -> None:
        with self._adapter_lifecycle_lock:
            self._stop_adapter_unlocked()
            self.clear_pending_approvals()
            if self.status != SessionStatus.EXITED:
                self.set_status(SessionStatus.IDLE)

    def on_adapter_exit(
        self,
        adapter: _BaseChatAdapter,
        exit_code: Optional[int],
        stderr_text: str,
    ) -> None:
        with self._lock:
            if self._adapter is not adapter:
                return
            self._adapter = None
            was_running = self.status in (SessionStatus.RUNNING, SessionStatus.NEEDS_INPUT)
        self.clear_pending_approvals()
        if was_running and exit_code not in (None, 0):
            detail = stderr_text.strip() or f"Agent process exited with code {exit_code}"
            self.append_message(role="assistant", kind="error", content=detail, status="error")
        if self.status != SessionStatus.EXITED:
            self.set_status(SessionStatus.IDLE, exit_code=exit_code)

    def terminate(self, close_code: int = 1000) -> None:
        with self._adapter_lifecycle_lock:
            with self._lock:
                adapter = self._adapter
                self._adapter = None
            exit_code = adapter.stop() if adapter is not None else None
            self.clear_pending_approvals()
            self.set_status(SessionStatus.EXITED, exit_code=exit_code)
            self._close_subscribers(close_code)


class ChatManager:
    def __init__(
        self,
        store: Store,
        on_status_change: Optional[StatusCallback] = None,
        on_session_updated: Optional[SessionUpdatedCallback] = None,
    ) -> None:
        self._store = store
        self._on_status_change = on_status_change
        self._on_session_updated = on_session_updated
        self._lock = threading.Lock()
        self._sessions: Dict[str, ChatSession] = {}

    def create_session(
        self,
        worktree_id: str,
        cwd: str,
        agent_type: str,
        title: Optional[str] = None,
        permission_mode: str = PermissionMode.DEFAULT.value,
        model: str = "",
        reasoning_effort: str = "",
        provider_session_id: str = "",
        env_overrides: Optional[Dict[str, str]] = None,
        check_binary: bool = True,
        title_source: Optional[str] = None,
    ) -> ChatSession:
        if not os.path.isdir(cwd):
            raise ValidationError(f"Worktree directory does not exist: {cwd}")
        if agent_type not in _CHAT_AGENT_TYPES:
            raise ValidationError(f"Chat mode only supports claude or codex, got: {agent_type}")
        if permission_mode not in _VALID_PERMISSION_MODES:
            raise ValidationError(f"Invalid permission_mode: {permission_mode}")
        clean_effort = reasoning_effort.strip()
        if clean_effort and not _VALID_EFFORT_RE.match(clean_effort):
            raise ValidationError("Invalid reasoning_effort")
        if check_binary and resolve_binary(agent_type) is None:
            raise ValidationError(f"Executable not found on PATH: {agent_type}")

        clean_env = _validate_env_overrides(env_overrides)
        now = utc_now_iso()
        explicit_title = (title or "").strip()
        default_label = "Claude Chat" if agent_type == AgentType.CLAUDE.value else "Codex Chat"
        resolved_title_source = (
            title_source
            if title_source is not None
            else ("user" if explicit_title else "default")
        )
        record = SessionRecord(
            id=_new_id(),
            worktree_id=worktree_id,
            title=explicit_title or default_label,
            agent_type=agent_type,
            command=agent_type,
            cwd=cwd,
            tmux_session=None,
            env_overrides_json=json.dumps(redact_env_overrides(clean_env)),
            created_at=now,
            mode=SessionMode.CHAT.value,
            provider_session_id=provider_session_id.strip(),
            model=model.strip(),
            reasoning_effort=clean_effort,
            permission_mode=permission_mode,
            title_source=resolved_title_source,
            updated_at=now,
        )
        session = ChatSession(
            record=record,
            store=self._store,
            on_status_change=self._on_status_change,
            on_session_updated=self._on_session_updated,
            env_overrides=clean_env,
        )
        with self._lock:
            self._sessions[record.id] = session
        return session

    def get(self, session_id: str) -> Optional[ChatSession]:
        with self._lock:
            return self._sessions.get(session_id)

    def get_or_load(self, session_id: str) -> ChatSession:
        existing = self.get(session_id)
        if existing is not None:
            return existing
        record = self._store.get_session(session_id)
        if record is None:
            raise NotFoundError(f"Session not found: {session_id}")
        if record.mode != SessionMode.CHAT.value:
            raise ValidationError(f"Session {session_id} is not a chat session")
        session = ChatSession(
            record=record,
            store=self._store,
            on_status_change=self._on_status_change,
            on_session_updated=self._on_session_updated,
        )
        with self._lock:
            raced = self._sessions.get(session_id)
            if raced is None:
                self._sessions[session_id] = session
                return session
            return raced

    def summarize_record(self, record: SessionRecord) -> Dict[str, Any]:
        live = self.get(record.id)
        if live is not None:
            return live.summary()
        data = record.to_dict()
        data["status"] = SessionStatus.IDLE.value
        data["exit_code"] = None
        data["pid"] = None
        data["pending_approval_count"] = 0
        return data

    def send_message(
        self,
        session_id: str,
        text: str,
        permission_mode: Optional[str] = None,
        model: Optional[str] = None,
        attachment_ids: Optional[List[str]] = None,
    ) -> Tuple[ChatMessage, Dict[str, Any]]:
        session = self.get_or_load(session_id)
        updates: Dict[str, Any] = {}
        if permission_mode is not None:
            if permission_mode not in _VALID_PERMISSION_MODES:
                raise ValidationError(f"Invalid permission_mode: {permission_mode}")
            updates["permission_mode"] = permission_mode
        if model is not None:
            updates["model"] = model.strip()
        msg = session.send_user_message(
            text,
            attachment_ids=attachment_ids,
            setting_updates=updates or None,
        )
        return msg, session.summary()

    def steer_message(
        self,
        session_id: str,
        text: str,
        attachment_ids: Optional[List[str]] = None,
    ) -> Tuple[ChatMessage, Dict[str, Any]]:
        session = self.get_or_load(session_id)
        msg = session.steer_message(text, attachment_ids=attachment_ids)
        return msg, session.summary()

    def rewind_session(self, session_id: str, message_id: str) -> Dict[str, Any]:
        session = self.get_or_load(session_id)
        return session.rewind_to_message(message_id)

    def interrupt(self, session_id: str) -> None:
        session = self.get_or_load(session_id)
        session.interrupt()

    def resolve_approval(
        self,
        session_id: str,
        request_id: str,
        decision: str,
        message: str = "",
    ) -> None:
        session = self.get_or_load(session_id)
        session.resolve_approval(request_id, decision, message=message)

    def import_native_session(
        self,
        worktree: Worktree,
        agent_type: str,
        provider_session_id: str,
        title: Optional[str] = None,
    ) -> ChatSession:
        derived_title, transcript = load_native_transcript(
            agent_type=agent_type,
            provider_session_id=provider_session_id,
            worktree_path=worktree.path,
        )
        explicit_title = (title or "").strip()
        chosen_title = explicit_title or derived_title
        session = self.create_session(
            worktree_id=worktree.id,
            cwd=worktree.path,
            agent_type=agent_type,
            title=chosen_title,
            provider_session_id=provider_session_id,
            check_binary=False,
            title_source="user" if explicit_title else "auto",
        )
        try:
            self._store.create_session(session.record)
            for item in transcript:
                self._store.append_chat_message(
                    session_id=session.record.id,
                    role=item["role"],
                    kind=item["kind"],
                    content=item["content"],
                    metadata=item.get("metadata"),
                    status="done",
                    created_at=item.get("created_at"),
                )
        except Exception:
            self.terminate_session(session.record.id)
            raise
        return session

    def terminate_session(self, session_id: str) -> None:
        with self._lock:
            session = self._sessions.pop(session_id, None)
        if session is not None:
            session.terminate(close_code=1000)

    def terminate_for_worktree(self, worktree_id: str) -> None:
        with self._lock:
            matching_ids = [
                sid for sid, sess in self._sessions.items() if sess.record.worktree_id == worktree_id
            ]
        for sid in matching_ids:
            self.terminate_session(sid)

    def shutdown_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            session.terminate(close_code=1001)
