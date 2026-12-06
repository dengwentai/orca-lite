from __future__ import annotations

from dataclasses import dataclass, field
import threading
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from ..models import (
    ConflictError,
    NotFoundError,
    SessionStatus,
    ValidationError,
    new_id,
    utc_now_iso,
    validate_attachment_ids,
)

if TYPE_CHECKING:
    from .session import ChatSession


class _DrainStaleError(Exception):
    pass


@dataclass
class QueuedTurn:
    id: str
    text: str
    attachment_ids: List[str] = field(default_factory=list)
    attachments: List[Dict[str, Any]] = field(default_factory=list)
    setting_updates: Dict[str, Any] = field(default_factory=dict)
    extra_metadata: Dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=utc_now_iso)

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "attachment_ids": list(self.attachment_ids),
            "attachments": [dict(a) for a in self.attachments],
            "created_at": self.created_at,
        }


class SessionQueue:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: List[QueuedTurn] = []
        self._paused: bool = False
        self._draining: bool = False
        self._generation: int = 0

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "items": [item.to_public_dict() for item in self._items],
                "paused": self._paused,
            }

    def is_empty(self) -> bool:
        with self._lock:
            return not self._items

    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    def enqueue(
        self,
        text: str,
        *,
        attachment_ids: Optional[List[str]] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
        setting_updates: Optional[Dict[str, Any]] = None,
        extra_metadata: Optional[Dict[str, Any]] = None,
    ) -> QueuedTurn:
        item = QueuedTurn(
            id=new_id(),
            text=text,
            attachment_ids=list(attachment_ids or []),
            attachments=[dict(a) for a in (attachments or [])],
            setting_updates=dict(setting_updates or {}),
            extra_metadata=dict(extra_metadata or {}),
        )
        with self._lock:
            self._items.append(item)
        return item

    def _requeue_if_generation(
        self,
        item: QueuedTurn,
        expected_gen: int,
        index: int = 0,
        *,
        restore_paused: bool = False,
    ) -> bool:
        with self._lock:
            if self._generation != expected_gen:
                return False
            clamped = max(0, min(index, len(self._items)))
            self._items.insert(clamped, item)
            if restore_paused:
                self._paused = True
            return True

    def _remove_with_index(self, item_id: str) -> Tuple[Optional[int], Optional[QueuedTurn], int, bool]:
        clean = (item_id or "").strip()
        with self._lock:
            gen = self._generation
            was_paused = self._paused
            if not clean:
                return None, None, gen, was_paused
            for idx, item in enumerate(self._items):
                if item.id == clean:
                    removed = self._items.pop(idx)
                    if not self._items:
                        self._paused = False
                    return idx, removed, gen, was_paused
            return None, None, gen, was_paused

    def remove(self, item_id: str) -> Optional[QueuedTurn]:
        _, removed, _, _ = self._remove_with_index(item_id)
        return removed

    def clear(self) -> List[QueuedTurn]:
        with self._lock:
            self._generation += 1
            removed = list(self._items)
            self._items.clear()
            self._paused = False
            return removed

    def pause_if_non_empty(self) -> bool:
        with self._lock:
            if not self._items or self._paused:
                return False
            self._paused = True
            return True

    def resume(self) -> bool:
        with self._lock:
            was_paused = self._paused
            self._paused = False
            return was_paused or bool(self._items)

    def _pop_next_ready(self) -> Tuple[Optional[QueuedTurn], int]:
        with self._lock:
            gen = self._generation
            if not self._items or self._paused:
                return None, gen
            return self._items.pop(0), gen

    def schedule_drain(self, session: ChatSession) -> None:
        if not session.is_accepting_messages():
            return
        with self._lock:
            if self._draining or not self._items or self._paused:
                return
            self._draining = True
        worker = threading.Thread(
            target=self._drain_loop,
            args=(session,),
            name=f"orca-queue-{session.record.id}",
            daemon=True,
        )
        worker.start()

    def _drain_loop(self, session: ChatSession) -> None:
        stop_draining = False
        try:
            while True:
                if not session.is_accepting_messages() or session.status != SessionStatus.IDLE:
                    stop_draining = True
                    return
                item, gen = self._pop_next_ready()
                if item is None:
                    return
                session.broadcast_queue_updated()

                def _check_fresh(expected: int = gen) -> None:
                    with self._lock:
                        if self._generation != expected:
                            raise _DrainStaleError()

                try:
                    session.send_user_message(
                        item.text,
                        attachment_ids=item.attachment_ids or None,
                        setting_updates=item.setting_updates or None,
                        extra_metadata=item.extra_metadata or None,
                        before_send=_check_fresh,
                    )
                except _DrainStaleError:
                    stop_draining = True
                    return
                except ConflictError:
                    stop_draining = True
                    if session.is_accepting_messages() and self._requeue_if_generation(item, gen, 0):
                        session.broadcast_queue_updated()
                    return
                except Exception as exc:
                    session.broadcast_error(f"Queued message failed: {exc}")
                    session.broadcast_queue_updated()
                    continue
                return
        finally:
            should_reschedule = False
            with self._lock:
                self._draining = False
                if (
                    not stop_draining
                    and self._items
                    and not self._paused
                    and session.is_accepting_messages()
                    and session.status == SessionStatus.IDLE
                ):
                    should_reschedule = True
            if should_reschedule:
                self.schedule_drain(session)

    def enqueue_for_session(
        self,
        session: ChatSession,
        text: str,
        *,
        attachment_ids: Optional[List[str]] = None,
        setting_updates: Optional[Dict[str, Any]] = None,
        extra_metadata: Optional[Dict[str, Any]] = None,
        immediate_if_idle: bool = True,
    ) -> Dict[str, Any]:
        session.assert_accepting_messages()
        clean_atts = validate_attachment_ids(attachment_ids) if attachment_ids else []
        if not (text or "").strip() and not clean_atts:
            raise ValidationError("Message text or attachments are required")
        attachments_meta = session.validate_queued_input(text, clean_atts)
        if immediate_if_idle and session.status == SessionStatus.IDLE and (self.is_empty() or self.is_paused()):
            try:
                msg = session.send_user_message(
                    text,
                    attachment_ids=clean_atts or None,
                    setting_updates=setting_updates,
                    extra_metadata=extra_metadata,
                )
                return {
                    "sent": True,
                    "queued": False,
                    "message": msg.to_dict(),
                    "session": session.summary(),
                    "queue": self.snapshot(),
                }
            except ConflictError:
                session.assert_accepting_messages()
        item = self.enqueue(
            text,
            attachment_ids=clean_atts,
            attachments=attachments_meta,
            setting_updates=setting_updates,
            extra_metadata=extra_metadata,
        )
        session.broadcast_queue_updated()
        if immediate_if_idle and session.status == SessionStatus.IDLE and not self.is_paused():
            self.schedule_drain(session)
        return {
            "sent": False,
            "queued": item.to_public_dict(),
            "session": session.summary(),
            "queue": self.snapshot(),
        }

    def remove_for_session(self, session: ChatSession, item_id: str) -> Dict[str, Any]:
        removed = self.clear() if item_id == "*" else self.remove(item_id)
        if item_id != "*" and removed is None:
            raise NotFoundError(f"Queued message not found: {item_id}")
        session.broadcast_queue_updated()
        return {"ok": True, "queue": self.snapshot()}

    def steer_for_session(self, session: ChatSession, item_id: str) -> Dict[str, Any]:
        session.assert_accepting_messages()
        idx, item, gen, was_paused = self._remove_with_index(item_id)
        if item is None or idx is None:
            raise NotFoundError(f"Queued message not found: {item_id}")
        session.broadcast_queue_updated()
        try:
            msg = session.steer_message(
                item.text,
                attachment_ids=item.attachment_ids or None,
                extra_metadata=item.extra_metadata or None,
            )
        except Exception:
            if session.is_accepting_messages() and self._requeue_if_generation(
                item, gen, idx, restore_paused=was_paused
            ):
                session.broadcast_queue_updated()
                if session.status == SessionStatus.IDLE and not self.is_paused():
                    self.schedule_drain(session)
            raise
        return {
            "message": msg.to_dict(),
            "session": session.summary(),
            "queue": self.snapshot(),
        }

    def resume_for_session(self, session: ChatSession) -> Dict[str, Any]:
        session.assert_accepting_messages()
        self.resume()
        session.broadcast_queue_updated()
        if session.status == SessionStatus.IDLE:
            self.schedule_drain(session)
        return {"ok": True, "queue": self.snapshot()}
