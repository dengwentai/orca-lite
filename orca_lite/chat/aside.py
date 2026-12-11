from __future__ import annotations

from dataclasses import replace
import json
import sqlite3
import threading
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Set, Tuple

from ..models import (
    ORCA_CTL_ENV_KEYS,
    AgentType,
    ConflictError,
    NotFoundError,
    PermissionMode,
    SessionMode,
    SessionRecord,
    SessionStatus,
    ValidationError,
    new_id,
    redact_env_overrides,
    utc_now_iso,
)
from ..store import Store
from .codex_adapter import fork_codex_thread
from .common import _find_last_assistant_uuid, _is_steered_message

if TYPE_CHECKING:
    from .session import ChatManager, ChatSession

ASIDE_IDLE_STOP_SECONDS = 180.0
MAX_ASIDE_QUOTE_CHARS = 2000


def format_aside_prompt(quote: str, prompt: str) -> str:
    quoted = "\n".join(f"> {line}" for line in quote.splitlines())
    return f"Regarding this excerpt from your previous response:\n{quoted}\n\n{prompt}"


def _validate_aside_text(raw: Any, field_name: str, max_len: Optional[int] = None) -> str:
    if not isinstance(raw, str) or "\x00" in raw or not raw.strip():
        raise ValidationError(f"{field_name} must be a non-empty string without null bytes")
    clean = raw.strip()
    if max_len is not None and len(clean) > max_len:
        raise ValidationError(f"{field_name} must be at most {max_len} characters")
    return clean


def _strip_orca_ctl_env(env: Optional[Dict[str, str]]) -> Dict[str, str]:
    if not env:
        return {}
    return {k: v for k, v in env.items() if k not in ORCA_CTL_ENV_KEYS}


def translate_aside_event(
    aside_session: ChatSession,
    payload: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    rec = aside_session.record
    ev_type = payload.get("type")
    if ev_type == "message_added":
        return {
            "type": "aside_message",
            "aside_id": rec.id,
            "anchor_message_id": rec.aside_anchor_message_id,
            "message": payload["message"],
        }
    if ev_type == "message_delta":
        return {
            "type": "aside_delta",
            "aside_id": rec.id,
            "anchor_message_id": rec.aside_anchor_message_id,
            "message_id": payload["message_id"],
            "field": payload["field"],
            "delta": payload["delta"],
        }
    if ev_type == "message_updated":
        return {
            "type": "aside_message_update",
            "aside_id": rec.id,
            "anchor_message_id": rec.aside_anchor_message_id,
            "message": payload["message"],
        }
    if ev_type == "status":
        status_val = payload.get("status")
        if status_val == SessionStatus.EXITED.value:
            return None
        return {
            "type": "aside_status",
            "aside_id": rec.id,
            "anchor_message_id": rec.aside_anchor_message_id,
            "status": status_val,
            "activity": aside_session.activity_snapshot(),
        }
    if ev_type == "activity":
        if aside_session.status == SessionStatus.EXITED:
            return None
        return {
            "type": "aside_status",
            "aside_id": rec.id,
            "anchor_message_id": rec.aside_anchor_message_id,
            "status": aside_session.status.value,
            "activity": payload.get("activity", ""),
        }
    if ev_type == "snapshot":
        return {
            "type": "aside_sync",
            "aside_id": rec.id,
            "anchor_message_id": rec.aside_anchor_message_id,
            "messages": payload.get("messages") or [],
            "status": (payload.get("session") or {}).get("status", SessionStatus.IDLE.value),
            "activity": payload.get("activity") or "",
        }
    return None


class AsideManager:
    def __init__(
        self,
        chat_manager: ChatManager,
        store: Store,
        idle_stop_seconds: float = ASIDE_IDLE_STOP_SECONDS,
    ) -> None:
        self._chat_manager = chat_manager
        self._store = store
        self.idle_stop_seconds = float(idle_stop_seconds)
        self._lock = threading.Lock()
        self._sessions: Dict[str, ChatSession] = {}
        self._idle_timers: Dict[str, Tuple[threading.Timer, object]] = {}
        self._deleted_ids: Set[str] = set()
        self._closed = False

    def get(self, aside_id: str) -> Optional[ChatSession]:
        with self._lock:
            return self._sessions.get(aside_id)

    def _cancel_idle_timer(self, aside_id: str) -> None:
        with self._lock:
            entry = self._idle_timers.pop(aside_id, None)
        if entry is not None:
            entry[0].cancel()

    def _schedule_idle_timer(self, aside_id: str) -> None:
        delay = self.idle_stop_seconds
        if delay <= 0:
            return
        prev_timer: Optional[threading.Timer] = None
        with self._lock:
            if self._closed or aside_id in self._deleted_ids or aside_id not in self._sessions:
                return
            prev_entry = self._idle_timers.pop(aside_id, None)
            if prev_entry is not None:
                prev_timer = prev_entry[0]
            token = object()
            timer = threading.Timer(delay, self._reap_idle_aside, args=(aside_id, token))
            timer.daemon = True
            self._idle_timers[aside_id] = (timer, token)
            timer.start()
        if prev_timer is not None:
            prev_timer.cancel()

    def _reap_idle_aside(self, aside_id: str, token: object) -> None:
        with self._lock:
            entry = self._idle_timers.get(aside_id)
            if entry is None or entry[1] is not token:
                return
            self._idle_timers.pop(aside_id, None)
            sess = self._sessions.get(aside_id)
        if sess is not None:
            sess.stop_idle_adapter()

    def _make_event_handler(
        self,
        main_session_id: str,
        aside_id: str,
    ) -> Callable[[Dict[str, Any]], None]:
        def _handle(payload: Dict[str, Any]) -> None:
            aside_session = self.get(aside_id)
            if aside_session is None:
                return
            if payload.get("type") == "status":
                if payload.get("status") == SessionStatus.IDLE.value:
                    self._schedule_idle_timer(aside_id)
                else:
                    self._cancel_idle_timer(aside_id)
            event = translate_aside_event(aside_session, payload)
            if event is None:
                return
            main_session = self._chat_manager.get(main_session_id)
            if main_session is not None:
                main_session.broadcast_event(event)

        return _handle

    def serialize_aside(
        self,
        aside_rec: SessionRecord,
        live_session: Optional[ChatSession] = None,
    ) -> Dict[str, Any]:
        live = live_session if live_session is not None else self.get(aside_rec.id)
        rec = live.record if live is not None else aside_rec
        return {
            "id": rec.id,
            "anchor_session_id": rec.aside_anchor_session_id,
            "anchor_message_id": rec.aside_anchor_message_id,
            "quote": rec.aside_quote,
            "status": live.status.value if live is not None else SessionStatus.IDLE.value,
            "activity": live.activity_snapshot() if live is not None else "",
            "created_at": rec.created_at,
            "updated_at": rec.updated_at or rec.created_at,
            "messages": [m.to_dict() for m in self._store.list_chat_messages(rec.id)],
        }

    def list_asides_serialized(self, anchor_session_id: str) -> List[Dict[str, Any]]:
        return [self.serialize_aside(rec) for rec in self._store.list_asides(anchor_session_id)]

    def _get_or_load_aside_session(
        self,
        aside_rec: SessionRecord,
        env_overrides: Optional[Dict[str, str]] = None,
    ) -> ChatSession:
        with self._lock:
            if self._closed:
                raise ConflictError("Aside manager is closed")
            if aside_rec.id in self._deleted_ids:
                raise NotFoundError(f"Aside not found: {aside_rec.id}")
            existing = self._sessions.get(aside_rec.id)
            if existing is not None:
                return existing
        session = self._chat_manager.build_aside_session(
            aside_rec,
            env_overrides=_strip_orca_ctl_env(env_overrides),
            on_aside_event=self._make_event_handler(aside_rec.aside_anchor_session_id, aside_rec.id),
        )
        with self._lock:
            if self._closed:
                raise ConflictError("Aside manager is closed")
            if aside_rec.id in self._deleted_ids:
                raise NotFoundError(f"Aside not found: {aside_rec.id}")
            raced = self._sessions.get(aside_rec.id)
            if raced is not None:
                return raced
            if self._store.get_session(aside_rec.id) is None:
                raise NotFoundError(f"Aside not found: {aside_rec.id}")
            self._sessions[aside_rec.id] = session
            return session

    def _stop_and_remove_live(self, aside_id: str, close_code: int = 1000) -> None:
        with self._lock:
            self._deleted_ids.add(aside_id)
            timer_entry = self._idle_timers.pop(aside_id, None)
            sess = self._sessions.pop(aside_id, None)
        if timer_entry is not None:
            timer_entry[0].cancel()
        if sess is not None:
            sess.terminate(close_code=close_code)

    def create_aside(
        self,
        main_session_id: str,
        message_id: Any,
        quote: Any,
        prompt: Any,
    ) -> Dict[str, Any]:
        clean_msg_id = _validate_aside_text(message_id, "message_id")
        clean_quote = _validate_aside_text(quote, "quote", max_len=MAX_ASIDE_QUOTE_CHARS)
        clean_prompt = _validate_aside_text(prompt, "prompt")
        with self._lock:
            if self._closed:
                raise ConflictError("Aside manager is closed")

        main_session = self._chat_manager.get_or_load(main_session_id)
        with main_session.fork_context() as (parent_rec, parent_env, parent_resume_at_uuid):
            source_sid = (parent_rec.provider_session_id or parent_rec.pending_fork_session_id or "").strip()
            if not source_sid:
                raise ValidationError("Send at least one completed turn before creating an aside")

            all_msgs = self._store.list_chat_messages(parent_rec.id)
            anchor_msg = next(
                (
                    m
                    for m in all_msgs
                    if m.id == clean_msg_id
                    and m.role == "assistant"
                    and m.kind == "text"
                    and m.status not in ("running", "streaming")
                    and not (m.metadata or {}).get("parent_tool_use_id")
                    and bool((m.content or "").strip())
                ),
                None,
            )
            if anchor_msg is None:
                raise ValidationError("Side chat can only be created on a completed assistant response")

            target_turn_msg = next(
                (
                    m
                    for m in reversed(all_msgs)
                    if m.seq < anchor_msg.seq and m.role == "user" and not _is_steered_message(m)
                ),
                None,
            )
            next_user_seq = next(
                (
                    m.seq
                    for m in all_msgs
                    if m.seq > anchor_msg.seq and m.role == "user" and not _is_steered_message(m)
                ),
                None,
            )
            is_last_turn = next_user_seq is None
            included_msgs = all_msgs if is_last_turn else [m for m in all_msgs if m.seq < next_user_seq]

            aside_env = _strip_orca_ctl_env(parent_env)
            if parent_rec.agent_type == AgentType.CODEX.value:
                last_turn_id: Optional[str] = None
                if not is_last_turn and target_turn_msg is not None:
                    raw_tid = str((target_turn_msg.metadata or {}).get("turn_id") or "").strip()
                    if raw_tid:
                        last_turn_id = raw_tid
                new_provider_sid = fork_codex_thread(
                    cwd=parent_rec.cwd,
                    source_thread_id=source_sid,
                    permission_mode=PermissionMode.READ_ONLY.value,
                    model=parent_rec.model,
                    last_turn_id=last_turn_id,
                    env_overrides=aside_env,
                    is_aside=True,
                )
                pending_fork_sid = ""
                pending_fork_resume_at = ""
            else:
                new_provider_sid = ""
                pending_fork_sid = source_sid
                if not is_last_turn:
                    anchor_uuid = str((anchor_msg.metadata or {}).get("provider_uuid") or "").strip()
                    min_seq = target_turn_msg.seq if target_turn_msg is not None else 0
                    fallback_resume = (
                        parent_resume_at_uuid
                        or (parent_rec.pending_fork_resume_at if not parent_rec.provider_session_id else "")
                    )
                    pending_fork_resume_at = (
                        _find_last_assistant_uuid(included_msgs, min_seq=min_seq)
                        or anchor_uuid
                        or fallback_resume
                    )
                else:
                    pending_fork_resume_at = (
                        parent_resume_at_uuid
                        or (parent_rec.pending_fork_resume_at if not parent_rec.provider_session_id else "")
                    )

            now = utc_now_iso()
            aside_rec = replace(
                parent_rec,
                id=new_id(),
                title="Aside",
                tmux_session=None,
                env_overrides_json=json.dumps(redact_env_overrides(aside_env)),
                created_at=now,
                mode=SessionMode.CHAT.value,
                provider_session_id=new_provider_sid,
                permission_mode=PermissionMode.READ_ONLY.value,
                title_source="aside",
                updated_at=now,
                fork_parent_session_id=parent_rec.id,
                pending_fork_session_id=pending_fork_sid,
                pending_fork_resume_at=pending_fork_resume_at,
                pending_resume_at="",
                archived=False,
                parent_session_id="",
                aside_anchor_session_id=main_session_id,
                aside_anchor_message_id=clean_msg_id,
                aside_quote=clean_quote,
            )
            created_in_db = False
            broadcasted_created = False
            aside_session: Optional[ChatSession] = None
            try:
                main_session.assert_accepting_messages()
                if self._store.get_session(main_session_id) is None:
                    raise NotFoundError(f"Session not found: {main_session_id}")
                self._store.create_session(aside_rec)
                created_in_db = True
                aside_session = self._chat_manager.build_aside_session(
                    aside_rec,
                    env_overrides=aside_env,
                    on_aside_event=self._make_event_handler(main_session_id, aside_rec.id),
                )
                with self._lock:
                    if self._closed:
                        raise ConflictError("Aside manager is closed")
                    if not main_session.is_accepting_messages():
                        raise ConflictError("Chat session has been terminated")
                    self._sessions[aside_rec.id] = aside_session
                main_session.broadcast_event(
                    {"type": "aside_created", "aside": self.serialize_aside(aside_rec, aside_session)}
                )
                broadcasted_created = True
                aside_session.send_user_message(
                    clean_prompt,
                    provider_text=format_aside_prompt(clean_quote, clean_prompt),
                )
            except Exception:
                self._stop_and_remove_live(aside_rec.id)
                if aside_session is not None:
                    aside_session.terminate()
                if created_in_db:
                    self._store.delete_session(aside_rec.id)
                if broadcasted_created:
                    main_session.broadcast_event(
                        {
                            "type": "aside_deleted",
                            "aside_id": aside_rec.id,
                            "anchor_message_id": clean_msg_id,
                        }
                    )
                raise
            return self.serialize_aside(aside_session.record, aside_session)

    def send_aside_message(
        self,
        main_session_id: str,
        aside_id: str,
        text: Any,
    ) -> Dict[str, Any]:
        clean_text = _validate_aside_text(text, "text")
        aside_rec = self._store.get_session(aside_id)
        if aside_rec is None or aside_rec.aside_anchor_session_id != main_session_id:
            raise NotFoundError(f"Aside not found: {aside_id}")
        main_session = self._chat_manager.get_or_load(main_session_id)
        self._cancel_idle_timer(aside_id)
        aside_session = self._get_or_load_aside_session(
            aside_rec,
            env_overrides=main_session.user_env_overrides(),
        )
        if aside_session.status == SessionStatus.EXITED or not aside_session.is_accepting_messages():
            self._stop_and_remove_live(aside_id)
            raise NotFoundError(f"Aside not found: {aside_id}")
        try:
            msg = aside_session.send_user_message(clean_text)
        except sqlite3.IntegrityError as exc:
            self._stop_and_remove_live(aside_id)
            aside_session.terminate()
            raise NotFoundError(f"Aside not found: {aside_id}") from exc
        except (ConflictError, ValidationError) as exc:
            with self._lock:
                was_deleted = aside_id in self._deleted_ids
            if was_deleted or not aside_session.is_accepting_messages():
                self._stop_and_remove_live(aside_id)
                aside_session.terminate()
                raise NotFoundError(f"Aside not found: {aside_id}") from exc
            raise
        return {
            "aside": self.serialize_aside(aside_session.record, aside_session),
            "message": msg.to_dict(),
        }

    def delete_aside(self, main_session_id: str, aside_id: str) -> bool:
        aside_rec = self._store.get_session(aside_id)
        if aside_rec is None or aside_rec.aside_anchor_session_id != main_session_id:
            raise NotFoundError(f"Aside not found: {aside_id}")
        with self._lock:
            if aside_id in self._deleted_ids:
                raise NotFoundError(f"Aside not found: {aside_id}")
            self._deleted_ids.add(aside_id)
            timer_entry = self._idle_timers.pop(aside_id, None)
            live = self._sessions.pop(aside_id, None)
        if timer_entry is not None:
            timer_entry[0].cancel()
        if live is not None:
            live.terminate(close_code=1000)
        self._store.delete_session(aside_id)
        main_session = self._chat_manager.get(main_session_id)
        if main_session is not None:
            main_session.broadcast_event(
                {
                    "type": "aside_deleted",
                    "aside_id": aside_id,
                    "anchor_message_id": aside_rec.aside_anchor_message_id,
                }
            )
        return True

    def cleanup_for_main_session(self, main_session_id: str) -> None:
        with self._lock:
            matching = [
                aid
                for aid, sess in self._sessions.items()
                if sess.record.aside_anchor_session_id == main_session_id
            ]
        for aid in matching:
            self._stop_and_remove_live(aid)

    def cleanup_for_worktree(self, worktree_id: str) -> None:
        with self._lock:
            matching = [
                aid
                for aid, sess in self._sessions.items()
                if sess.record.worktree_id == worktree_id
            ]
        for aid in matching:
            self._stop_and_remove_live(aid)

    def cleanup_orphaned_asides(self, main_session_id: str) -> List[str]:
        deleted_ids = self._store.delete_orphaned_asides(main_session_id)
        for aid in deleted_ids:
            self._stop_and_remove_live(aid)
        return deleted_ids

    def close_all(self) -> None:
        with self._lock:
            self._closed = True
            timers = [entry[0] for entry in self._idle_timers.values()]
            self._idle_timers.clear()
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for timer in timers:
            timer.cancel()
        for session in sessions:
            session.terminate(close_code=1001)
