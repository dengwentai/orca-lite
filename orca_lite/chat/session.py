from __future__ import annotations

from contextlib import contextmanager
import copy
from dataclasses import replace
import json
import os
import threading
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

from ..models import (
    CHAT_AGENT_TYPES, ORCA_CTL_ENV_KEYS, AgentType, Attachment, ChatMessage, ConflictError,
    NotFoundError, OrcaError, PendingApproval, PermissionMode, SessionMode, SessionRecord,
    SessionStatus, ValidationError, Worktree, new_id, normalize_permission_mode,
    redact_env_overrides, resolve_binary, utc_now_iso, validate_attachment_ids,
    validate_env_overrides, validate_model, validate_provider_session_id, validate_reasoning_effort,
)
from ..store import Store
from ..websocket import WebSocketConnection, broadcast_json, close_all_sockets
from .claude_adapter import ClaudeStreamAdapter
from .codex_adapter import CodexAppServerAdapter
from .codex_exec import CodexExecAdapter, fork_codex_thread
from .common import (
    ControlEnvProvider, SessionUpdatedCallback, StatusCallback,
    derive_session_title, rewrite_ctl_command,
)
from .process import _AppServerUnavailableError, _BaseChatAdapter
from .queue import SessionQueue
from .transcripts import load_native_transcript

if TYPE_CHECKING:
    from ..attachments import AttachmentStore

_CODEX_MID_REWIND_ERROR = (
    "Cannot rewind Codex mid-conversation without a valid turn anchor "
    "(or rewind to the first message to restart)"
)
_MAX_TOTAL_ATTACHMENT_BYTES = 25 * 1024 * 1024


def _format_session_summary(
    record: SessionRecord, status: SessionStatus, exit_code: Optional[int], pending_count: int
) -> Dict[str, Any]:
    data = record.to_dict()
    data["status"] = status.value
    data["exit_code"] = exit_code
    data["pid"] = None
    data["pending_approval_count"] = pending_count
    return data


def _find_last_assistant_uuid(messages: List[ChatMessage], min_seq: Optional[int] = None) -> Optional[str]:
    for msg in reversed(messages):
        if min_seq is not None and msg.seq < min_seq:
            break
        if msg.role == "assistant":
            raw_uuid = msg.metadata.get("provider_uuid")
            if isinstance(raw_uuid, str) and raw_uuid.strip():
                return raw_uuid.strip()
    return None


def _is_steered_message(msg: ChatMessage) -> bool:
    return bool((msg.metadata or {}).get("steered"))


def _build_user_msg_meta(
    extra_metadata: Optional[Dict[str, Any]], attachments: List[Attachment], *, steered: bool = False
) -> Dict[str, Any]:
    meta: Dict[str, Any] = dict(extra_metadata) if extra_metadata else {}
    if steered:
        meta["steered"] = True
    if attachments:
        meta["attachments"] = [att.to_public_dict() for att in attachments]
    return meta


def _clone_message_attachments(
    meta: Dict[str, Any],
    target_sid: str,
    parent_sid: str,
    clone_fn: Optional[Callable[[str, str, str], Optional[Attachment]]],
    cache: Dict[str, Dict[str, Any]],
) -> None:
    raw_atts = meta.get("attachments")
    if not isinstance(raw_atts, list) or clone_fn is None:
        return
    next_atts: List[Dict[str, Any]] = []
    for item in raw_atts:
        if not isinstance(item, dict):
            continue
        src_id = str(item.get("id") or "").strip()
        if not src_id:
            continue
        if src_id in cache:
            next_atts.append(dict(cache[src_id]))
            continue
        cloned = clone_fn(src_id, target_sid, parent_sid)
        if cloned is not None:
            pub = cloned.to_public_dict()
            cache[src_id] = pub
            next_atts.append(dict(pub))
    meta["attachments"] = next_atts


class ChatSession:
    def __init__(
        self,
        record: SessionRecord,
        store: Store,
        on_status_change: Optional[StatusCallback] = None,
        on_session_updated: Optional[SessionUpdatedCallback] = None,
        env_overrides: Optional[Dict[str, str]] = None,
        control_env_provider: Optional[ControlEnvProvider] = None,
    ) -> None:
        self.record = record
        self.store = store
        self.status = SessionStatus.IDLE
        self.exit_code: Optional[int] = None
        self._env_overrides = dict(env_overrides or {})
        self._control_env_provider = control_env_provider
        self._on_status_change = on_status_change
        self._on_session_updated = on_session_updated
        self._lock = threading.Lock()
        self._adapter_lifecycle_lock = threading.Lock()
        self._broadcast_lock = threading.Lock()
        self._subscribers: Set[WebSocketConnection] = set()
        self._pending_approvals: Dict[str, PendingApproval] = {}
        self._resolving_approvals: Set[str] = set()
        self._adapter: Optional[_BaseChatAdapter] = None
        self._restart_adapter_on_next_turn = False
        self._use_codex_exec_fallback = False
        self._resume_at_uuid: Optional[str] = record.pending_resume_at.strip() or None
        self._terminating = False
        self._queue = SessionQueue()
        self.context_usage: Optional[Dict[str, Any]] = None
        self.todos: List[Dict[str, Any]] = []
        self._todos_explanation: str = ""
        self.activity: str = ""

    def set_resume_at_uuid(self, value: Optional[str]) -> None:
        clean = value.strip() if isinstance(value, str) and value.strip() else ""
        with self._lock:
            self._resume_at_uuid = clean or None
            needs_persist = self.record.pending_resume_at != clean
        if needs_persist:
            try:
                self.update_record_fields(broadcast=False, pending_resume_at=clean)
            except NotFoundError:
                pass

    def consume_resume_at_uuid(self) -> Optional[str]:
        with self._lock:
            val = self._resume_at_uuid or (self.record.pending_resume_at.strip() or None)
            self._resume_at_uuid = None
            needs_persist = bool(self.record.pending_resume_at)
        if needs_persist:
            try:
                self.update_record_fields(broadcast=False, pending_resume_at="")
            except NotFoundError:
                pass
        return val

    def _refresh_record(self) -> None:
        refreshed = self.store.get_session(self.record.id)
        if refreshed is not None:
            with self._lock:
                self.record = refreshed

    def _assert_idle_locked(self, busy_msg: str) -> None:
        if self.status == SessionStatus.EXITED or self._terminating:
            raise ConflictError("Chat session has been terminated")
        if self.status in (SessionStatus.RUNNING, SessionStatus.NEEDS_INPUT):
            raise ConflictError(busy_msg)

    def is_accepting_messages(self) -> bool:
        with self._lock:
            return not self._terminating and self.status != SessionStatus.EXITED

    def assert_accepting_messages(self) -> None:
        if not self.is_accepting_messages():
            raise ConflictError("Chat session has been terminated")

    def validate_queued_input(self, text: str, attachment_ids: Optional[List[str]]) -> List[Dict[str, Any]]:
        _, _, resolved = self._prepare_turn_input(text, attachment_ids)
        return [att.to_public_dict() for att in resolved]

    def queue_snapshot(self) -> Dict[str, Any]:
        return self._queue.snapshot()

    def broadcast_queue_updated(self) -> None:
        self._broadcast({"type": "queue_updated", "queue": self._queue.snapshot()})

    def broadcast_error(self, message: str) -> None:
        self._broadcast({"type": "error", "error": message})

    def enqueue_message(self, text: str, **kwargs: Any) -> Dict[str, Any]:
        return self._queue.enqueue_for_session(self, text, **kwargs)

    def remove_queued_message(self, item_id: str) -> Dict[str, Any]:
        return self._queue.remove_for_session(self, item_id)

    def steer_queued_message(self, item_id: str) -> Dict[str, Any]:
        return self._queue.steer_for_session(self, item_id)

    def resume_queue(self) -> Dict[str, Any]:
        return self._queue.resume_for_session(self)

    def summary(self) -> Dict[str, Any]:
        with self._lock:
            return _format_session_summary(self.record, self.status, self.exit_code, len(self._pending_approvals))

    def pending_approvals_list(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [a.to_dict() for a in self._pending_approvals.values()]

    def set_context_usage(self, usage: Optional[Dict[str, Any]]) -> None:
        val = dict(usage) if isinstance(usage, dict) else None
        with self._lock:
            self.context_usage = val
        self._broadcast({"type": "context_usage", "context_usage": copy.deepcopy(val)})

    def set_todos(self, todos: List[Dict[str, Any]], explanation: Optional[str] = None) -> None:
        clean = [dict(t) for t in todos if isinstance(t, dict)]
        expl = str(explanation).strip() if isinstance(explanation, str) and explanation.strip() else ""
        with self._lock:
            self.todos, self._todos_explanation = clean, expl
        self._broadcast({"type": "todos_updated", "todos": copy.deepcopy(clean), "explanation": expl})

    def context_usage_snapshot(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self.context_usage)

    def todos_snapshot(self) -> List[Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self.todos)

    def set_activity(self, text: str) -> None:
        cleaned = text.strip() if isinstance(text, str) else ""
        with self._lock:
            if cleaned == self.activity:
                return
            self.activity = cleaned
        self._broadcast({"type": "activity", "activity": cleaned})

    def activity_snapshot(self) -> str:
        with self._lock:
            return self.activity

    def snapshot_payload(self) -> Dict[str, Any]:
        messages = [m.to_dict() for m in self.store.list_chat_messages(self.record.id)]
        with self._lock:
            ctx, todos = copy.deepcopy(self.context_usage), copy.deepcopy(self.todos)
            todos_expl, activity = self._todos_explanation, self.activity
        return {
            "type": "snapshot",
            "session": self.summary(),
            "messages": messages,
            "pending_approvals": self.pending_approvals_list(),
            "context_usage": ctx,
            "todos": todos,
            "todos_explanation": todos_expl,
            "activity": activity,
            "queue": self.queue_snapshot(),
        }

    def subscribe(self, ws: WebSocketConnection) -> None:
        with self._broadcast_lock:
            payload = self.snapshot_payload()
            with self._lock:
                if self.status != SessionStatus.EXITED:
                    self._subscribers.add(ws)
            if not ws.send_json(payload):
                with self._lock:
                    self._subscribers.discard(ws)

    def unsubscribe(self, ws: WebSocketConnection) -> None:
        with self._lock:
            self._subscribers.discard(ws)

    def _broadcast(self, payload: Dict[str, Any]) -> None:
        with self._broadcast_lock:
            with self._lock:
                targets = list(self._subscribers)
            broadcast_json(targets, payload, self._subscribers, self._lock)

    @contextmanager
    def fork_context(self) -> Iterator[Tuple[SessionRecord, Dict[str, str], bool, str]]:
        with self._adapter_lifecycle_lock:
            with self._lock:
                self._assert_idle_locked("Stop the active turn before forking")
                snapshot = (
                    self.record, dict(self._env_overrides),
                    self._use_codex_exec_fallback, (self._resume_at_uuid or self.record.pending_resume_at or "").strip(),
                )
            yield snapshot

    def _emit_status_events(
        self, sid: str, wt_id: str, new_status: SessionStatus, exit_code: Optional[int], changed: bool, cleared_activity: bool
    ) -> None:
        if cleared_activity:
            self._broadcast({"type": "activity", "activity": ""})
        if changed:
            self._broadcast({"type": "status", "status": new_status.value, "exit_code": exit_code})
            if self._on_status_change is not None:
                self._on_status_change(sid, wt_id, new_status, exit_code)
        if new_status == SessionStatus.IDLE:
            self._queue.schedule_drain(self)

    def set_status(self, new_status: SessionStatus, exit_code: Optional[int] = None) -> None:
        changed = cleared_activity = False
        with self._lock:
            if (self.status == SessionStatus.EXITED or self._terminating) and new_status != SessionStatus.EXITED:
                return
            if self.status != new_status or self.exit_code != exit_code:
                self.status, self.exit_code, changed = new_status, exit_code, True
            if new_status in (SessionStatus.IDLE, SessionStatus.EXITED) and self.activity:
                self.activity, cleared_activity = "", True
            sid, wt_id = self.record.id, self.record.worktree_id
        self._emit_status_events(sid, wt_id, new_status, exit_code, changed, cleared_activity)

    def transition_status(
        self,
        expected_from: SessionStatus,
        new_status: SessionStatus,
        *,
        require_no_pending: bool = False,
        exit_code: Optional[int] = None,
    ) -> bool:
        changed = cleared_activity = False
        with self._lock:
            if self.status != expected_from:
                return False
            if self._terminating and new_status != SessionStatus.EXITED:
                return False
            if require_no_pending and self._pending_approvals:
                return False
            if self.status != new_status or self.exit_code != exit_code:
                self.status, self.exit_code, changed = new_status, exit_code, True
            if new_status in (SessionStatus.IDLE, SessionStatus.EXITED) and self.activity:
                self.activity, cleared_activity = "", True
            sid, wt_id = self.record.id, self.record.worktree_id
        self._emit_status_events(sid, wt_id, new_status, exit_code, changed, cleared_activity)
        return changed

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
        self, provider_session_id: Optional[str] = None, resolved_model: Optional[str] = None
    ) -> None:
        fields: Dict[str, Any] = {}
        with self._lock:
            if provider_session_id and provider_session_id != self.record.provider_session_id:
                fields["provider_session_id"] = provider_session_id
            if provider_session_id and (self.record.pending_fork_session_id or self.record.pending_fork_resume_at):
                fields["pending_fork_session_id"] = ""
                fields["pending_fork_resume_at"] = ""
            if resolved_model and resolved_model != self.record.resolved_model:
                fields["resolved_model"] = resolved_model
        if fields:
            self.update_record_fields(**fields)

    def adapter_env_overrides(self) -> Dict[str, str]:
        with self._lock:
            rec, merged = self.record, dict(self._env_overrides)
        for key in ORCA_CTL_ENV_KEYS:
            merged.pop(key, None)
        if self._control_env_provider is None:
            return merged
        control_env = self._control_env_provider(rec.id, rec.worktree_id, rec.parent_session_id)
        if not control_env:
            return merged
        has_user_path, user_path = "PATH" in merged, merged.get("PATH") or ""
        ctrl_path = control_env.get("PATH")
        for key, val in control_env.items():
            if key != "PATH":
                merged[key] = val
        if ctrl_path:
            bin_dir = ctrl_path.split(os.pathsep, 1)[0]
            if has_user_path:
                parts = [p for p in user_path.split(os.pathsep) if p and p != bin_dir]
                merged["PATH"] = f"{bin_dir}{os.pathsep}{os.pathsep.join(parts)}" if parts else bin_dir
            else:
                merged["PATH"] = ctrl_path
        return merged

    def _apply_settings_unlocked(self, fields: Dict[str, Any]) -> None:
        if not fields:
            return
        clean_fields = dict(fields)
        if "permission_mode" in clean_fields:
            clean_fields["permission_mode"] = normalize_permission_mode(clean_fields["permission_mode"])
        if "model" in clean_fields:
            clean_fields["model"] = validate_model(clean_fields["model"])
        if "reasoning_effort" in clean_fields:
            clean_fields["reasoning_effort"] = validate_reasoning_effort(clean_fields["reasoning_effort"])
        with self._lock:
            if clean_fields.get("archived") is True and self.status in (SessionStatus.RUNNING, SessionStatus.NEEDS_INPUT):
                raise ConflictError("Stop the active session before archiving")
            rec = self.record
            settings_changed = any(
                key in clean_fields and clean_fields[key] != getattr(rec, key)
                for key in ("permission_mode", "model", "reasoning_effort")
            )
            is_idle = self.status == SessionStatus.IDLE
        self.update_record_fields(**clean_fields)
        if settings_changed and is_idle:
            self._stop_adapter_unlocked()
            self.clear_pending_approvals()
            with self._lock:
                self._restart_adapter_on_next_turn = False
            if self.status != SessionStatus.EXITED:
                self.set_status(SessionStatus.IDLE)
        elif settings_changed:
            with self._lock:
                self._restart_adapter_on_next_turn = True

    def update_settings(self, **fields: Any) -> Dict[str, Any]:
        with self._adapter_lifecycle_lock:
            self._apply_settings_unlocked(fields)
            return self.summary()

    def append_message(
        self, role: str, kind: str, content: str, metadata: Optional[Dict[str, Any]] = None, status: str = "done"
    ) -> ChatMessage:
        msg = self.store.append_chat_message(
            session_id=self.record.id, role=role, kind=kind, content=content, metadata=metadata, status=status
        )
        self._refresh_record()
        self._broadcast({"type": "message_added", "message": msg.to_dict()})
        return msg

    def patch_message_metadata(
        self, msg_id: str, updater: Callable[[Dict[str, Any], ChatMessage], Any],
        *, content: Optional[str] = None, status: Optional[str] = None, broadcast: bool = True,
    ) -> Optional[ChatMessage]:
        existing = self.store.get_chat_message(msg_id)
        if existing is None:
            return None
        meta = dict(existing.metadata)
        outcome = updater(meta, existing)
        if outcome is False:
            return None
        resolved_status = outcome if isinstance(outcome, str) else status
        if broadcast:
            return self.update_message(msg_id, content=content, metadata=meta, status=resolved_status)
        return self.store.update_chat_message(msg_id, content=content, metadata=meta, status=resolved_status)

    def emit_message_delta(
        self, msg_id: str, field: str, delta: str, full_content: str,
        *, persist_now: bool = True, output_truncated: Optional[bool] = None,
    ) -> None:
        if persist_now:
            if field == "output":
                def _apply_output(meta: Dict[str, Any], _existing: ChatMessage) -> None:
                    meta["output"] = full_content
                    if output_truncated:
                        meta["output_truncated"] = True

                self.patch_message_metadata(msg_id, _apply_output, broadcast=False)
            else:
                self.store.update_chat_message(msg_id, content=full_content)
        self._broadcast({"type": "message_delta", "message_id": msg_id, "field": field, "delta": delta})

    def update_message(
        self, msg_id: str, content: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None,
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
            if self.status == SessionStatus.EXITED or self._terminating:
                raise ConflictError("Chat session has been terminated")
            existing, agent_type = self._adapter, self.record.agent_type
            use_fallback, needs_restart = self._use_codex_exec_fallback, self._restart_adapter_on_next_turn
            self._restart_adapter_on_next_turn = False
        if existing is not None and existing.is_alive() and not needs_restart:
            return existing
        if existing is not None:
            with self._lock:
                if self._adapter is existing:
                    self._adapter = None
            existing.stop()

        adapter_env = self.adapter_env_overrides()
        spawned: Optional[_BaseChatAdapter] = None
        if agent_type == AgentType.CLAUDE.value:
            spawned = ClaudeStreamAdapter(self, env_overrides=adapter_env)
            spawned.start()
        elif agent_type == AgentType.CODEX.value:
            if not use_fallback:
                primary = CodexAppServerAdapter(self, env_overrides=adapter_env)
                try:
                    primary.start()
                    spawned = primary
                except _AppServerUnavailableError:
                    with self._lock:
                        self._use_codex_exec_fallback = True
            if spawned is None:
                spawned = CodexExecAdapter(self, env_overrides=adapter_env)
                spawned.start()
        else:
            raise ValidationError(f"Unsupported chat agent_type: {agent_type}")

        with self._lock:
            terminated = self.status == SessionStatus.EXITED or self._terminating
            if not terminated:
                self._adapter = spawned
        if terminated:
            spawned.stop()
            raise ConflictError("Chat session has been terminated")
        return spawned

    def _resolve_attachments(self, attachment_ids: Optional[List[str]]) -> List[Attachment]:
        if not attachment_ids:
            return []
        clean_ids = validate_attachment_ids(attachment_ids)
        resolved: List[Attachment] = []
        seen: Set[str] = set()
        total_bytes = 0
        for att_id in clean_ids:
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

    def _prepare_turn_input(
        self, text: str, attachment_ids: Optional[List[str]]
    ) -> Tuple[str, str, List[Attachment]]:
        adapter_text, title_text, _ = rewrite_ctl_command(text)
        resolved_attachments = self._resolve_attachments(attachment_ids)
        if not text.strip() and not resolved_attachments:
            raise ValidationError("Message text or attachments are required")
        return adapter_text, title_text, resolved_attachments

    def send_user_message(
        self, text: str, attachment_ids: Optional[List[str]] = None,
        setting_updates: Optional[Dict[str, Any]] = None, extra_metadata: Optional[Dict[str, Any]] = None,
        before_send: Optional[Callable[[], None]] = None,
    ) -> ChatMessage:
        if not text.strip() and not attachment_ids:
            raise ValidationError("Message text or attachments are required")
        with self._adapter_lifecycle_lock:
            if before_send is not None:
                before_send()
            with self._lock:
                self._assert_idle_locked("A turn is already in progress; steer or stop it first")
                prev_record = self.record
                needs_auto_title, was_archived = prev_record.title_source == "default", bool(prev_record.archived)
                saved_resume_at = (self._resume_at_uuid or prev_record.pending_resume_at or "").strip()

            adapter_text, title_text, resolved_attachments = self._prepare_turn_input(text, attachment_ids)
            rollback_settings: Dict[str, Any] = {}
            if setting_updates:
                for key in setting_updates:
                    if hasattr(prev_record, key):
                        rollback_settings[key] = getattr(prev_record, key)
                self._apply_settings_unlocked(setting_updates)
            with self._lock:
                had_adapter = self._adapter is not None
            msg_meta = _build_user_msg_meta(extra_metadata, resolved_attachments)
            user_msg = self.store.append_chat_message(
                session_id=self.record.id, role="user", kind="text", content=text, metadata=msg_meta, status="done"
            )
            if was_archived:
                self.update_record_fields(archived=False)
            self.set_status(SessionStatus.RUNNING)
            self._broadcast({"type": "message_added", "message": user_msg.to_dict()})
            try:
                adapter = self._ensure_adapter_unlocked()
                try:
                    adapter.send_user_message(adapter_text, user_msg_id=user_msg.id, attachments=resolved_attachments)
                except (ValidationError, _AppServerUnavailableError):
                    if not had_adapter or adapter.is_alive():
                        raise
                    adapter = self._ensure_adapter_unlocked()
                    adapter.send_user_message(adapter_text, user_msg_id=user_msg.id, attachments=resolved_attachments)
            except Exception:
                self.store.delete_chat_message(user_msg.id)
                restore_fields = dict(rollback_settings)
                if was_archived:
                    restore_fields["archived"] = True
                if restore_fields:
                    self.update_record_fields(**restore_fields)
                if saved_resume_at and not (self._resume_at_uuid or self.record.pending_resume_at):
                    self.set_resume_at_uuid(saved_resume_at)
                if rollback_settings or saved_resume_at:
                    self._stop_adapter_unlocked()
                self.set_status(SessionStatus.IDLE)
                self._broadcast(self.snapshot_payload())
                raise

            self._refresh_record()
            if needs_auto_title:
                self.update_title(derive_session_title(title_text, resolved_attachments), source="auto")
            return self.store.get_chat_message(user_msg.id) or user_msg

    def steer_message(
        self, text: str, attachment_ids: Optional[List[str]] = None, extra_metadata: Optional[Dict[str, Any]] = None
    ) -> ChatMessage:
        if not text.strip() and not attachment_ids:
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
            adapter_text, _, resolved_attachments = self._prepare_turn_input(text, attachment_ids)
            adapter.validate_steer()
            msg_meta = _build_user_msg_meta(extra_metadata, resolved_attachments, steered=True)
            user_msg = self.store.append_chat_message(
                session_id=self.record.id, role="user", kind="text", content=text, metadata=msg_meta, status="done"
            )
            try:
                adapter.steer(adapter_text, attachments=resolved_attachments)
            except Exception:
                self.store.delete_chat_message(user_msg.id)
                raise
            self._refresh_record()
            self._broadcast({"type": "message_added", "message": user_msg.to_dict()})
            return user_msg

    def _stop_adapter_unlocked(self) -> None:
        with self._lock:
            adapter, self._adapter = self._adapter, None
        if adapter is not None:
            adapter.stop()

    def _rewind_codex_unlocked(self, target: ChatMessage, is_first_user_turn: bool) -> None:
        target_turn_id = str(target.metadata.get("turn_id") or "").strip()
        with self._lock:
            existing, provider_sid, use_exec_fallback = (
                self._adapter, self.record.provider_session_id, self._use_codex_exec_fallback
            )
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
                candidate = CodexAppServerAdapter(self, env_overrides=self.adapter_env_overrides())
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

    def _rewind_claude_unlocked(self, is_first_user_turn: bool, prev_assistant_uuid: Optional[str]) -> None:
        with self._lock:
            adapter, self._adapter = self._adapter, None
            has_pending_fork = bool(self.record.pending_fork_session_id)
        resume_uuid = None if is_first_user_turn else prev_assistant_uuid
        if adapter is not None:
            if not adapter.rewind(resume_uuid):
                adapter.stop()
                self.set_resume_at_uuid(resume_uuid)
        else:
            self.set_resume_at_uuid(resume_uuid)
        if is_first_user_turn or not prev_assistant_uuid:
            self.set_resume_at_uuid(None)
            clear_fields = {
                key: ""
                for key in ("provider_session_id", "pending_fork_session_id", "pending_fork_resume_at")
                if getattr(self.record, key)
            }
            if clear_fields:
                self.update_record_fields(broadcast=False, **clear_fields)
        elif has_pending_fork:
            self.set_resume_at_uuid(None)
            self.update_record_fields(broadcast=False, pending_fork_resume_at=prev_assistant_uuid)

    def rewind_to_message(self, message_id: str) -> Dict[str, Any]:
        clean_id = message_id.strip() if isinstance(message_id, str) else ""
        if not clean_id:
            raise ValidationError("message_id is required")
        with self._adapter_lifecycle_lock:
            with self._lock:
                self._assert_idle_locked("Stop the active turn before rewinding")
                agent_type = self.record.agent_type
            target = self.store.get_chat_message(clean_id)
            if target is None or target.session_id != self.record.id:
                raise NotFoundError(f"Message not found: {clean_id}")
            if target.role != "user":
                raise ValidationError("Can only rewind to a user message")

            all_msgs = self.store.list_chat_messages(self.record.id)
            prior_msgs = [m for m in all_msgs if m.seq < target.seq]
            is_first_user_turn = not any(m.role == "user" for m in prior_msgs)
            if agent_type == AgentType.CODEX.value:
                self._rewind_codex_unlocked(target, is_first_user_turn)
            else:
                self._rewind_claude_unlocked(is_first_user_turn, _find_last_assistant_uuid(prior_msgs))

            self.store.delete_chat_messages_from_seq(self.record.id, target.seq)
            self._refresh_record()
            with self._lock:
                self.context_usage, self.todos, self._todos_explanation = None, [], ""
            self.set_activity("")
            self._queue.clear()
            self.clear_pending_approvals()
            self.set_status(SessionStatus.IDLE)
            snap = self.snapshot_payload()
            self._broadcast(snap)

        if self._on_session_updated is not None:
            self._on_session_updated(snap["session"])
        return {
            "ok": True, "rewound_text": target.content, "session": snap["session"],
            "messages": snap["messages"], "todos": snap["todos"], "context_usage": snap["context_usage"],
        }

    def resolve_approval(
        self, request_id: str, decision: str, message: str = "", answers: Optional[Dict[str, Any]] = None
    ) -> None:
        if decision not in ("allow", "allow_session", "deny"):
            raise ValidationError("decision must be 'allow', 'allow_session', or 'deny'")
        with self._lock:
            approval, adapter = self._pending_approvals.get(request_id), self._adapter
            if approval is not None and request_id in self._resolving_approvals:
                raise ConflictError("Approval is already being resolved")
            if approval is not None and adapter is not None:
                self._resolving_approvals.add(request_id)
        if approval is None:
            raise NotFoundError(f"Pending approval not found: {request_id}")
        if adapter is None:
            raise ValidationError("Chat adapter is not active")
        try:
            adapter.resolve_approval(request_id, decision, message=message, answers=answers)
            with self._lock:
                self._pending_approvals.pop(request_id, None)
        finally:
            with self._lock:
                self._resolving_approvals.discard(request_id)
        self._broadcast({"type": "approval_resolved", "request_id": request_id, "decision": decision})
        self.transition_status(SessionStatus.NEEDS_INPUT, SessionStatus.RUNNING, require_no_pending=True)

    def interrupt(self) -> None:
        with self._lock:
            adapter = self._adapter
            pending_ids = [
                req_id for req_id in list(self._pending_approvals.keys()) if req_id not in self._resolving_approvals
            ]
            for req_id in pending_ids:
                self._pending_approvals.pop(req_id, None)
            was_needs_input = self.status == SessionStatus.NEEDS_INPUT
        if self._queue.pause_if_non_empty():
            self.broadcast_queue_updated()
        for req_id in pending_ids:
            if adapter is not None:
                try:
                    adapter.resolve_approval(req_id, "deny", message="Interrupted by user")
                except (OrcaError, OSError):
                    pass
            self._broadcast({"type": "approval_resolved", "request_id": req_id, "decision": "deny"})
        if adapter is not None:
            adapter.interrupt()
        if was_needs_input:
            with self._lock:
                same_adapter = self._adapter is adapter
            if same_adapter and (adapter is None or not adapter.is_alive()):
                self.clear_pending_approvals()
                self.transition_status(SessionStatus.NEEDS_INPUT, SessionStatus.IDLE)
            else:
                self.transition_status(SessionStatus.NEEDS_INPUT, SessionStatus.RUNNING, require_no_pending=True)

    def on_adapter_exit(self, adapter: _BaseChatAdapter, exit_code: Optional[int], stderr_text: str) -> None:
        with self._lock:
            if self._adapter is not adapter:
                return
            self._adapter = None
            was_running = self.status in (SessionStatus.RUNNING, SessionStatus.NEEDS_INPUT)
        if not was_running:
            return
        with self._lock:
            if self._adapter is not None or self.status == SessionStatus.EXITED or self._terminating:
                return
            remaining = list(self._pending_approvals.keys())
            self._pending_approvals.clear()
        for req_id in remaining:
            self._broadcast({"type": "approval_resolved", "request_id": req_id, "decision": "expired"})
        if exit_code not in (None, 0):
            detail = stderr_text.strip() or f"Agent process exited with code {exit_code}"
            self.append_message(role="assistant", kind="error", content=detail, status="error")
        changed = cleared_activity = False
        with self._lock:
            if self._adapter is None and self.status != SessionStatus.EXITED and not self._terminating:
                if self.status != SessionStatus.IDLE or self.exit_code != exit_code:
                    self.status, self.exit_code, changed = SessionStatus.IDLE, exit_code, True
                if self.activity:
                    self.activity, cleared_activity = "", True
                sid, wt_id = self.record.id, self.record.worktree_id
        if changed or cleared_activity:
            self._emit_status_events(sid, wt_id, SessionStatus.IDLE, exit_code, changed, cleared_activity)

    def terminate(self, close_code: int = 1000) -> None:
        exit_code: Optional[int] = None
        if self._adapter_lifecycle_lock.acquire(blocking=False):
            try:
                with self._lock:
                    self._terminating = True
                    adapter, self._adapter = self._adapter, None
                exit_code = adapter.stop() if adapter is not None else None
            finally:
                self._adapter_lifecycle_lock.release()
        else:
            with self._lock:
                self._terminating = True
                adapter, self._adapter = self._adapter, None
            exit_code = adapter.stop() if adapter is not None else None
            if self._adapter_lifecycle_lock.acquire(timeout=2.0):
                try:
                    with self._lock:
                        extra, self._adapter = self._adapter, None
                    if extra is not None:
                        extra_code = extra.stop()
                        if exit_code is None:
                            exit_code = extra_code
                finally:
                    self._adapter_lifecycle_lock.release()
        self._queue.clear()
        self.clear_pending_approvals()
        self.set_status(SessionStatus.EXITED, exit_code=exit_code)
        close_all_sockets(self._subscribers, self._lock, close_code)


class ChatManager:
    def __init__(
        self,
        store: Store,
        on_status_change: Optional[StatusCallback] = None,
        on_session_updated: Optional[SessionUpdatedCallback] = None,
        control_env_provider: Optional[ControlEnvProvider] = None,
        attachments: Optional[AttachmentStore] = None,
    ) -> None:
        self._store = store
        self._on_status_change = on_status_change
        self._on_session_updated = on_session_updated
        self._control_env_provider = control_env_provider
        self._attachments = attachments
        self._lock = threading.Lock()
        self._sessions: Dict[str, ChatSession] = {}

    def _build_session(
        self, record: SessionRecord, env_overrides: Optional[Dict[str, str]] = None
    ) -> ChatSession:
        return ChatSession(
            record=record, store=self._store, on_status_change=self._on_status_change,
            on_session_updated=self._on_session_updated, env_overrides=env_overrides,
            control_env_provider=self._control_env_provider,
        )

    def create_session(
        self,
        worktree_id: str,
        cwd: str,
        agent_type: str,
        title: Optional[str] = None,
        permission_mode: str = PermissionMode.FULL.value,
        model: str = "",
        reasoning_effort: str = "",
        provider_session_id: str = "",
        env_overrides: Optional[Dict[str, str]] = None,
        check_binary: bool = True,
        title_source: Optional[str] = None,
        parent_session_id: str = "",
    ) -> ChatSession:
        if not os.path.isdir(cwd):
            raise ValidationError(f"Worktree directory does not exist: {cwd}")
        if agent_type not in CHAT_AGENT_TYPES:
            raise ValidationError(f"Chat mode only supports claude or codex, got: {agent_type}")
        permission_mode = normalize_permission_mode(permission_mode)
        clean_effort = validate_reasoning_effort(reasoning_effort)
        clean_model = validate_model(model)
        clean_provider_sid = validate_provider_session_id(provider_session_id)
        if check_binary and resolve_binary(agent_type) is None:
            raise ValidationError(f"Executable not found on PATH: {agent_type}")

        clean_env = validate_env_overrides(env_overrides)
        now = utc_now_iso()
        explicit_title = (title or "").strip()
        default_label = "Claude Chat" if agent_type == AgentType.CLAUDE.value else "Codex Chat"
        resolved_title_source = title_source if title_source is not None else ("user" if explicit_title else "default")
        record = SessionRecord(
            id=new_id(), worktree_id=worktree_id, title=explicit_title or default_label,
            agent_type=agent_type, command=agent_type, cwd=cwd, tmux_session=None,
            env_overrides_json=json.dumps(redact_env_overrides(clean_env)),
            created_at=now, mode=SessionMode.CHAT.value,
            provider_session_id=clean_provider_sid, model=clean_model,
            reasoning_effort=clean_effort, permission_mode=permission_mode,
            title_source=resolved_title_source, updated_at=now, parent_session_id=parent_session_id.strip(),
        )
        session = self._build_session(record, env_overrides=clean_env)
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
        session = self._build_session(record)
        with self._lock:
            raced = self._sessions.get(session_id)
            if raced is None:
                self._sessions[session_id] = session
                return session
            return raced

    def summarize_record(self, record: SessionRecord) -> Dict[str, Any]:
        live = self.get(record.id)
        return live.summary() if live is not None else _format_session_summary(record, SessionStatus.IDLE, None, 0)

    def send_message(
        self, session_id: str, text: str, permission_mode: Optional[str] = None, model: Optional[str] = None,
        attachment_ids: Optional[List[str]] = None, extra_metadata: Optional[Dict[str, Any]] = None,
    ) -> Tuple[ChatMessage, Dict[str, Any]]:
        session = self.get_or_load(session_id)
        updates: Dict[str, Any] = {}
        if permission_mode is not None:
            updates["permission_mode"] = normalize_permission_mode(permission_mode)
        if model is not None:
            updates["model"] = validate_model(model)
        msg = session.send_user_message(
            text, attachment_ids=attachment_ids, setting_updates=updates or None, extra_metadata=extra_metadata
        )
        return msg, session.summary()

    def steer_message(
        self, session_id: str, text: str, attachment_ids: Optional[List[str]] = None,
        extra_metadata: Optional[Dict[str, Any]] = None,
    ) -> Tuple[ChatMessage, Dict[str, Any]]:
        session = self.get_or_load(session_id)
        msg = session.steer_message(text, attachment_ids=attachment_ids, extra_metadata=extra_metadata)
        return msg, session.summary()

    def rewind_session(self, session_id: str, message_id: str) -> Dict[str, Any]:
        return self.get_or_load(session_id).rewind_to_message(message_id)

    def _select_fork_slice(
        self, all_msgs: List[ChatMessage], clean_turn_msg_id: str
    ) -> Tuple[Optional[ChatMessage], bool, List[ChatMessage]]:
        if clean_turn_msg_id:
            target = next((m for m in all_msgs if m.id == clean_turn_msg_id), None)
            if target is None:
                raise NotFoundError(f"Message not found: {clean_turn_msg_id}")
            if target.role != "user" or _is_steered_message(target):
                raise ValidationError("Can only fork after a user turn")
            next_user_seq = next(
                (m.seq for m in all_msgs if m.seq > target.seq and m.role == "user" and not _is_steered_message(m)),
                None,
            )
            if next_user_seq is not None:
                return target, False, [m for m in all_msgs if m.seq < next_user_seq]
            return target, True, list(all_msgs)
        last_user = next((m for m in reversed(all_msgs) if m.role == "user" and not _is_steered_message(m)), None)
        return last_user, True, list(all_msgs)

    def _resolve_fork_provider_state(
        self, parent_rec: SessionRecord, parent_env: Dict[str, str], use_codex_exec_fallback: bool,
        parent_resume_at_uuid: str, target_turn_msg: Optional[ChatMessage], is_last_turn: bool,
        included_msgs: List[ChatMessage],
    ) -> Tuple[str, str, str]:
        source_sid = (parent_rec.provider_session_id or parent_rec.pending_fork_session_id or "").strip()
        if not source_sid:
            return "", "", ""
        if parent_rec.agent_type == AgentType.CODEX.value:
            if use_codex_exec_fallback:
                raise ValidationError("Codex app-server is required to fork sessions")
            last_turn_id: Optional[str] = None
            if not is_last_turn:
                raw_tid = str(target_turn_msg.metadata.get("turn_id") or "").strip() if target_turn_msg is not None else ""
                if not raw_tid:
                    raise ValidationError("Cannot fork Codex from an earlier turn without a turn ID")
                last_turn_id = raw_tid
            new_sid = fork_codex_thread(
                cwd=parent_rec.cwd, source_thread_id=source_sid, permission_mode=parent_rec.permission_mode,
                model=parent_rec.model, last_turn_id=last_turn_id, env_overrides=parent_env,
            )
            return new_sid, "", ""
        pending_resume_at = ""
        if not is_last_turn:
            min_seq = target_turn_msg.seq if target_turn_msg is not None else 0
            checkpoint = _find_last_assistant_uuid(included_msgs, min_seq=min_seq)
            if not checkpoint:
                raise ValidationError("Cannot fork Claude from an earlier turn without a provider checkpoint")
            pending_resume_at = checkpoint
        elif parent_resume_at_uuid:
            pending_resume_at = parent_resume_at_uuid
        elif parent_rec.pending_fork_resume_at and not parent_rec.provider_session_id:
            pending_resume_at = parent_rec.pending_fork_resume_at
        return "", source_sid, pending_resume_at

    def fork_session(
        self,
        session_id: str,
        turn_message_id: Optional[str] = None,
        title: Optional[str] = None,
        clone_attachment: Optional[Callable[[str, str, str], Optional[Attachment]]] = None,
        cleanup_attachments: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        clone_fn = clone_attachment or (
            self._attachments.clone_attachment_for_session if self._attachments is not None else None
        )
        cleanup_fn = cleanup_attachments or (
            self._attachments.cleanup_session_attachments if self._attachments is not None else None
        )
        parent = self.get_or_load(session_id)
        with parent.fork_context() as (parent_rec, parent_env, use_codex_exec_fallback, parent_resume_at_uuid):
            all_msgs = self._store.list_chat_messages(parent_rec.id)
            clean_turn_msg_id = turn_message_id.strip() if isinstance(turn_message_id, str) else ""
            target_turn_msg, is_last_turn, included_msgs = self._select_fork_slice(all_msgs, clean_turn_msg_id)
            new_provider_sid, pending_fork_sid, pending_fork_resume_at = self._resolve_fork_provider_state(
                parent_rec, parent_env, use_codex_exec_fallback, parent_resume_at_uuid,
                target_turn_msg, is_last_turn, included_msgs,
            )
            explicit_title = (title or "").strip()
            if explicit_title:
                fork_title = explicit_title
            else:
                base_title = parent_rec.title.strip() or (
                    "Claude Chat" if parent_rec.agent_type == AgentType.CLAUDE.value else "Codex Chat"
                )
                if base_title.endswith(" (Fork)"):
                    base_title = base_title[:-7].strip() or base_title
                fork_title = f"{base_title} (Fork)"

            now = utc_now_iso()
            new_rec = replace(
                parent_rec,
                id=new_id(), title=fork_title, tmux_session=None, created_at=now,
                mode=SessionMode.CHAT.value, provider_session_id=new_provider_sid,
                title_source="user" if explicit_title else "auto", updated_at=now,
                fork_parent_session_id=parent_rec.id, pending_fork_session_id=pending_fork_sid,
                pending_fork_resume_at=pending_fork_resume_at, pending_resume_at="", archived=False, parent_session_id="",
            )
            created_in_db = False
            try:
                self._store.create_session(new_rec)
                created_in_db = True
                cloned_att_map: Dict[str, Dict[str, Any]] = {}
                for msg in included_msgs:
                    meta = copy.deepcopy(msg.metadata) if isinstance(msg.metadata, dict) else {}
                    _clone_message_attachments(meta, new_rec.id, parent_rec.id, clone_fn, cloned_att_map)
                    self._store.append_chat_message(
                        session_id=new_rec.id, role=msg.role, kind=msg.kind,
                        content=msg.content, metadata=meta, status=msg.status,
                    )
                forked_session = self._build_session(new_rec, env_overrides=parent_env)
                with self._lock:
                    self._sessions[new_rec.id] = forked_session
                snap = forked_session.snapshot_payload()
            except Exception:
                if cleanup_fn is not None:
                    cleanup_fn(new_rec.id)
                if created_in_db:
                    self._store.delete_session(new_rec.id)
                with self._lock:
                    self._sessions.pop(new_rec.id, None)
                raise
        return {"session": snap["session"], "messages": snap["messages"]}

    def interrupt(self, session_id: str) -> None:
        self.get_or_load(session_id).interrupt()

    def resolve_approval(
        self, session_id: str, request_id: str, decision: str, message: str = "", answers: Optional[Dict[str, Any]] = None
    ) -> None:
        self.get_or_load(session_id).resolve_approval(request_id, decision, message=message, answers=answers)

    def import_native_session(
        self, worktree: Worktree, agent_type: str, provider_session_id: str, title: Optional[str] = None
    ) -> ChatSession:
        derived_title, transcript = load_native_transcript(
            agent_type=agent_type, provider_session_id=provider_session_id, worktree_path=worktree.path
        )
        explicit_title = (title or "").strip()
        session = self.create_session(
            worktree_id=worktree.id, cwd=worktree.path, agent_type=agent_type,
            title=explicit_title or derived_title, provider_session_id=provider_session_id,
            check_binary=False, title_source="user" if explicit_title else "auto",
        )
        created_in_db = False
        try:
            self._store.create_session(session.record)
            created_in_db = True
            for item in transcript:
                self._store.append_chat_message(
                    session_id=session.record.id, role=item["role"], kind=item["kind"],
                    content=item["content"], metadata=item.get("metadata"),
                    status=item.get("status", "done"), created_at=item.get("created_at"),
                )
        except Exception:
            self.terminate_session(session.record.id)
            if created_in_db:
                self._store.delete_session(session.record.id)
            raise
        return session

    def terminate_session(self, session_id: str) -> None:
        with self._lock:
            session = self._sessions.pop(session_id, None)
        if session is not None:
            session.terminate(close_code=1000)

    def terminate_for_worktree(self, worktree_id: str) -> None:
        with self._lock:
            matching_ids = [sid for sid, sess in self._sessions.items() if sess.record.worktree_id == worktree_id]
        for sid in matching_ids:
            self.terminate_session(sid)

    def shutdown_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            session.terminate(close_code=1001)
