from __future__ import annotations

import copy
import json
import os
import signal
import sqlite3
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Set, Tuple

from .. import __version__
from ..models import (
    Attachment, ChatMessage, ConflictError, NotFoundError, PendingApproval,
    PermissionMode, SessionStatus, ValidationError, new_id, resolve_binary, utc_now_iso,
)
from .codex_items import (
    _CodexSubagentRegistry, _activity_for_codex_item_started, _build_codex_input_items,
    _build_subagent_activity_card_meta, _child_op_for_codex_item_started,
    _classify_codex_approval_request, _codex_orca_ctl_shell_config, _codex_permission_policy,
    _extract_subagent_activity_fields, _extract_subagent_thread_fields, _format_codex_question_answers,
    _is_codex_item_failed, _is_subagent_spawn_settled, _merge_codex_completed_item_meta,
    _merge_collab_spawn_card_meta, _parse_codex_token_usage, _patch_subagent_card_meta,
    _reduce_subagent_activity_update,
)
from .common import (
    _build_context_usage, _compact_single_line, _extract_reasoning_headline,
    _format_turn_summary_content, _match_question_answers, _normalize_questions,
    _normalize_todos, _summarize_codex_item_data, _summarize_tool_call,
    _truncate_tool_output, build_orca_ctl_pointer,
)
from .process import (
    _AppServerRpcError, _AppServerUnavailableError, _BaseChatAdapter, _drain_stderr_stream,
    _finalize_pipe_process, _iter_json_stream, _run_codex_app_server_rpc, _spawn_pipe_process,
    _stop_pipe_process, _write_json_line,
)

if TYPE_CHECKING:
    from .session import ChatSession

_DECISION_MAP = {"allow": "accept", "allow_session": "acceptForSession", "deny": "decline", "cancel": "cancel"}
_IGNORED_CHILD_NOTIFICATIONS = frozenset({
    "turn/started", "thread/name/updated", "thread/tokenUsage/updated",
    "turn/plan/updated", "thread/compacted", "error",
})
_TEXT_DELTA_METHODS = frozenset({
    "item/agentMessage/delta", "item/reasoning/summaryTextDelta",
    "item/reasoning/textDelta", "item/plan/delta",
})


class CodexAppServerAdapter(_BaseChatAdapter):
    def __init__(self, session: ChatSession, env_overrides: Optional[Dict[str, str]] = None) -> None:
        self._session = session
        self._env_overrides = dict(env_overrides or {})
        self._proc: Optional[subprocess.Popen[str]] = None
        self._write_lock = threading.Lock()
        self._rpc_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._next_rpc_id = 1
        self._pending_rpc: Dict[Any, Tuple[threading.Event, Dict[str, Any]]] = {}
        self._thread_id: str = session.record.provider_session_id
        self._turn_id: Optional[str] = None
        self._active_user_msg_id: Optional[str] = None
        self._active_turn_token: Optional[object] = None
        self._item_msgs: Dict[str, Dict[str, Any]] = {}
        self._child_item_keys: Set[str] = set()
        self._subagents = _CodexSubagentRegistry()
        self._approval_rpc_ids: Dict[str, Dict[str, Any]] = {}
        self._turn_started_at: Optional[float] = None
        self._last_token_usage: Dict[str, Any] = {}
        self._reader_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None
        self._stderr_tail: List[str] = []
        self._handshake_done = False

    def is_alive(self) -> bool:
        return (
            self._handshake_done
            and self._proc is not None
            and self._proc.poll() is None
            and not self._stop_event.is_set()
        )

    def _permission_policy(self) -> Tuple[str, str]:
        rec = self._session.record
        return _codex_permission_policy(rec.permission_mode, is_aside=bool(rec.aside_anchor_session_id))

    def _build_thread_params(self) -> Dict[str, Any]:
        rec = self._session.record
        approval_policy, sandbox = self._permission_policy()
        base_params: Dict[str, Any] = {"cwd": rec.cwd, "approvalPolicy": approval_policy, "sandbox": sandbox}
        if rec.model:
            base_params["model"] = rec.model
        if not rec.aside_anchor_session_id:
            ctl_cfg = _codex_orca_ctl_shell_config(self._env_overrides)
            if ctl_cfg is not None:
                base_params["developerInstructions"] = build_orca_ctl_pointer()
                if ctl_cfg:
                    base_params["config"] = ctl_cfg
        return base_params

    def _write_json(self, obj: Dict[str, Any], *, timeout: Optional[float] = None) -> None:
        _write_json_line(
            self._write_lock, self._proc, obj, _AppServerUnavailableError,
            "codex app-server is not running", "Failed writing to codex app-server",
            timeout=timeout,
        )

    def _rpc_call(
        self,
        method: str,
        params: Dict[str, Any],
        timeout: float = 10.0,
        *,
        write_timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        ev = threading.Event()
        box: Dict[str, Any] = {}
        with self._rpc_lock:
            req_id = self._next_rpc_id
            self._next_rpc_id += 1
            self._pending_rpc[req_id] = (ev, box)
        try:
            self._write_json(
                {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
                timeout=write_timeout,
            )
            if not ev.wait(timeout=timeout):
                raise _AppServerUnavailableError(f"codex app-server RPC timeout for {method}")
        finally:
            with self._rpc_lock:
                self._pending_rpc.pop(req_id, None)
        if "closed" in box:
            raise _AppServerUnavailableError(f"codex app-server exited during {method}")
        if "error" in box:
            err = box["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise _AppServerRpcError(f"codex app-server error in {method}: {msg}")
        res = box.get("result")
        return res if isinstance(res, dict) else {}

    def start(self, allow_new_fallback: bool = True) -> None:
        if self.is_alive():
            return
        codex_bin = resolve_binary("codex")
        if not codex_bin:
            raise ValidationError("Executable not found on PATH: codex")
        self._stop_event.clear()
        self._handshake_done = False
        try:
            proc = _spawn_pipe_process([codex_bin, "app-server"], self._session.record.cwd, self._env_overrides)
        except OSError as exc:
            raise _AppServerUnavailableError(f"Failed launching codex app-server: {exc}") from exc
        with self._state_lock:
            self._proc = proc

        sid = self._session.record.id
        self._reader_thread = threading.Thread(
            target=self._read_stdout, args=(proc,), name=f"orca-codex-out-{sid}", daemon=True
        )
        self._stderr_thread = threading.Thread(
            target=self._read_stderr, args=(proc,), name=f"orca-codex-err-{sid}", daemon=True
        )
        self._reader_thread.start()
        self._stderr_thread.start()

        try:
            init_params = {
                "clientInfo": {"name": "orca_lite", "title": "Orca Lite", "version": __version__},
                "capabilities": {"experimentalApi": True},
            }
            self._rpc_call("initialize", init_params, timeout=6.0)
            self._write_json({"jsonrpc": "2.0", "method": "initialized", "params": {}})

            rec = self._session.record
            base_params = self._build_thread_params()
            thread_res: Optional[Dict[str, Any]] = None
            if rec.provider_session_id:
                try:
                    thread_res = self._rpc_call(
                        "thread/resume", {"threadId": rec.provider_session_id, **base_params}, timeout=8.0
                    )
                except _AppServerUnavailableError:
                    if not allow_new_fallback or self._proc is None or self._proc.poll() is not None:
                        raise
            if thread_res is None:
                if not allow_new_fallback:
                    raise _AppServerRpcError("Cannot resume Codex thread without provider_session_id")
                thread_res = self._rpc_call("thread/start", base_params, timeout=8.0)

            thread_obj = thread_res.get("thread") if isinstance(thread_res.get("thread"), dict) else {}
            thread_id = str(
                thread_obj.get("id") or thread_res.get("threadId") or thread_res.get("id") or rec.provider_session_id or ""
            )
            model = str(thread_obj.get("model") or thread_res.get("model") or "")
            self._thread_id = thread_id
            if thread_id or model:
                self._session.update_provider_metadata(
                    provider_session_id=thread_id or None, resolved_model=model or None
                )
            self._handshake_done = True
        except Exception:
            self.stop()
            raise

    def _record_user_turn_id(self, turn_id: str, msg_id: Optional[str] = None) -> None:
        if not turn_id:
            return
        if not msg_id:
            with self._state_lock:
                msg_id = self._active_user_msg_id
        if not msg_id:
            return

        def _apply(meta: Dict[str, Any], _msg: ChatMessage) -> bool:
            if meta.get("turn_id") == turn_id:
                return False
            meta["turn_id"] = turn_id
            return True

        self._session.patch_message_metadata(msg_id, _apply)

    def send_user_message(
        self, text: str, user_msg_id: Optional[str] = None, attachments: Optional[List[Attachment]] = None
    ) -> None:
        if not self.is_alive():
            raise ValidationError("codex app-server is not running")
        turn_token = object()
        with self._state_lock:
            self._active_user_msg_id = user_msg_id
            self._active_turn_token = turn_token
        approval_policy, sandbox = self._permission_policy()
        params: Dict[str, Any] = {
            "threadId": self._thread_id,
            "input": _build_codex_input_items(text, attachments),
            "approvalPolicy": approval_policy,
            "sandbox": sandbox,
        }
        if self._session.record.model:
            params["model"] = self._session.record.model
        if self._session.record.reasoning_effort:
            params["effort"] = self._session.record.reasoning_effort
        try:
            res = self._rpc_call("turn/start", params, timeout=10.0)
        except _AppServerUnavailableError as exc:
            with self._state_lock:
                if self._active_turn_token is turn_token:
                    self._active_user_msg_id = None
                    self._active_turn_token = None
            raise ValidationError(str(exc)) from exc
        turn_obj = res.get("turn") if isinstance(res.get("turn"), dict) else {}
        turn_id = turn_obj.get("id") or res.get("turnId") or res.get("id")
        if isinstance(turn_id, str) and turn_id:
            with self._state_lock:
                if self._active_turn_token is turn_token:
                    self._turn_id = turn_id
            self._record_user_turn_id(turn_id, msg_id=user_msg_id)

    def validate_steer(self) -> None:
        if not self.is_alive():
            raise ValidationError("codex app-server is not running")
        with self._state_lock:
            thread_id, active_turn_id = self._thread_id, self._turn_id
        if not thread_id or not active_turn_id:
            raise ConflictError("No active turn to steer")

    def steer(self, text: str, attachments: Optional[List[Attachment]] = None) -> None:
        self.validate_steer()
        with self._state_lock:
            thread_id, active_turn_id = self._thread_id, self._turn_id
        if not thread_id or not active_turn_id:
            raise ConflictError("No active turn to steer")
        params = {
            "threadId": thread_id,
            "expectedTurnId": active_turn_id,
            "input": _build_codex_input_items(text, attachments),
        }
        try:
            self._rpc_call("turn/steer", params, timeout=10.0)
        except _AppServerUnavailableError as exc:
            raise ValidationError(str(exc)) from exc

    def rewind(self, anchor: Optional[str] = None) -> bool:
        if not anchor:
            return False
        if not self.is_alive():
            self.start(allow_new_fallback=False)
        with self._state_lock:
            thread_id = self._thread_id or self._session.record.provider_session_id
        if not thread_id:
            return False
        self._rpc_call("thread/revert", {"threadId": thread_id, "beforeTurnId": anchor}, timeout=10.0)
        with self._state_lock:
            self._item_msgs.clear()
            self._child_item_keys.clear()
            self._subagents.clear()
            self._approval_rpc_ids.clear()
            self._turn_id = None
            self._active_user_msg_id = None
            self._active_turn_token = None
        return True

    def resolve_approval(
        self, request_id: str, decision: str, message: str = "", answers: Optional[Dict[str, Any]] = None
    ) -> None:
        with self._state_lock:
            entry = self._approval_rpc_ids.get(request_id)
        if entry is None:
            raise NotFoundError(f"Approval request not found: {request_id}")
        rpc_id = entry["rpc_id"]
        entry_kind = str(entry.get("kind") or "approval")
        if entry_kind == "question":
            if decision in ("deny", "cancel"):
                result_obj: Dict[str, Any] = {"answers": {}}
            else:
                questions = entry.get("questions") if isinstance(entry.get("questions"), list) else []
                result_obj = _format_codex_question_answers(_match_question_answers(questions, answers, key_by="id"))
        elif entry_kind == "permissions" or "permissions" in str(entry.get("method") or ""):
            if decision in ("allow", "allow_session"):
                granted = entry.get("permissions")
                result_obj = {
                    "permissions": granted if isinstance(granted, dict) else {},
                    "scope": "session" if decision == "allow_session" else "turn",
                }
            else:
                result_obj = {"permissions": {}, "scope": "turn"}
        else:
            result_obj = {"decision": _DECISION_MAP.get(decision, "decline")}
        try:
            self._write_json({"jsonrpc": "2.0", "id": rpc_id, "result": result_obj})
        except _AppServerUnavailableError as exc:
            raise ValidationError(str(exc)) from exc
        with self._state_lock:
            self._approval_rpc_ids.pop(request_id, None)

    def interrupt(self) -> None:
        with self._state_lock:
            thread_id, turn_id = self._thread_id, self._turn_id
        if not turn_id:
            return
        if thread_id and self.is_alive():
            try:
                self._rpc_call(
                    "turn/interrupt",
                    {"threadId": thread_id, "turnId": turn_id},
                    timeout=3.0,
                    write_timeout=0.5,
                )
                return
            except _AppServerRpcError:
                return
            except _AppServerUnavailableError:
                pass
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGINT)
            except OSError:
                pass

    def stop(self) -> Optional[int]:
        self._stop_event.set()
        self._handshake_done = False
        self._wake_pending_rpcs()
        with self._state_lock:
            proc = self._proc
            self._approval_rpc_ids.clear()
        if proc is None:
            return None
        code = _stop_pipe_process(proc, self._write_lock, self._reader_thread, self._stderr_thread)
        with self._state_lock:
            if self._proc is proc:
                self._proc = None
        return code

    def _wake_pending_rpcs(self) -> None:
        with self._rpc_lock:
            pending = list(self._pending_rpc.values())
            self._pending_rpc.clear()
        for ev, box in pending:
            box["closed"] = True
            ev.set()

    def _read_stderr(self, proc: subprocess.Popen[str]) -> None:
        _drain_stderr_stream(proc.stderr, self._stderr_tail, self._state_lock)

    def _append_notice(self, content: str, notice_kind: str) -> None:
        self._session.append_message(
            role="system", kind="notice", content=content, metadata={"notice_kind": notice_kind}, status="done"
        )

    def _finalize_item_entries(self, entries: List[Dict[str, Any]], *, ignore_errors: bool = False) -> None:
        for entry in entries:
            try:
                self._session.update_message(
                    entry["msg_id"], content=entry["content"], metadata=entry["metadata"], status="done"
                )
            except (sqlite3.Error, OSError):
                if not ignore_errors:
                    raise

    def _ensure_item_message(
        self, item_id: str, kind: str, initial_content: str = "", metadata: Optional[Dict[str, Any]] = None,
        status: str = "streaming", *, is_child: bool = False,
    ) -> Dict[str, Any]:
        with self._state_lock:
            existing = self._item_msgs.get(item_id)
            if existing is not None:
                return existing
        msg = self._session.append_message(
            role="assistant", kind=kind, content=initial_content, metadata=metadata, status=status
        )
        entry = {"msg_id": msg.id, "kind": kind, "content": initial_content, "metadata": dict(metadata or {})}
        with self._state_lock:
            self._item_msgs[item_id] = entry
            if is_child:
                self._child_item_keys.add(item_id)
        return entry

    def _finalize_child_items(self, child_tid: str) -> None:
        prefix = f"{child_tid}:"
        with self._state_lock:
            child_keys = [k for k in self._item_msgs if k in self._child_item_keys and k.startswith(prefix)]
            child_entries = [self._item_msgs.pop(k) for k in child_keys]
            self._child_item_keys.difference_update(child_keys)
        self._finalize_item_entries(child_entries)

    def _patch_subagent_card(
        self, call_id: Optional[str], msg_id: str, updater: Callable[[Dict[str, Any], ChatMessage], Any],
        *, status: Optional[str] = None,
    ) -> Optional[ChatMessage]:
        updated = self._session.patch_message_metadata(msg_id, updater, status=status)
        if updated is not None and call_id:
            with self._state_lock:
                live_entry = self._item_msgs.get(call_id)
                if live_entry is not None:
                    live_entry["metadata"] = dict(updated.metadata)
        return updated

    def _spawn_subagent_card(self, call_id: str, title: str, meta: Dict[str, Any], thread_id: str = "") -> None:
        msg = self._session.append_message(
            role="assistant", kind="tool_use", content=title, metadata=meta, status="running"
        )
        with self._state_lock:
            self._subagents.bind(call_id, msg.id, thread_id)

    def _update_parent_subagent_card(
        self, call_id: str, *, current_op: Optional[str] = None, last_message: Optional[str] = None
    ) -> None:
        with self._state_lock:
            msg_id = self._subagents.get_msg_id(call_id)
        if not msg_id:
            return

        def _apply(meta: Dict[str, Any], _msg: ChatMessage) -> bool:
            changed = False
            if current_op is not None and meta.get("subagent_current_op") != current_op:
                meta["subagent_current_op"] = current_op
                changed = True
            if last_message is not None and meta.get("subagent_last_message") != last_message:
                meta["subagent_last_message"] = last_message
                changed = True
            return changed

        self._patch_subagent_card(call_id, msg_id, _apply)

    def _handle_subagent_thread_started(self, thread: Dict[str, Any]) -> None:
        fields = _extract_subagent_thread_fields(thread, self._thread_id)
        if fields is None:
            return
        child_tid = fields["child_tid"]
        with self._state_lock:
            existing_call_id, existing_msg_id = self._subagents.get_by_thread(child_tid)
        if existing_msg_id:
            self._patch_subagent_card(
                existing_call_id,
                existing_msg_id,
                lambda meta, _msg: _patch_subagent_card_meta(
                    meta, agent_path=fields["agent_path"], nickname=fields["nickname"],
                    agent_name=fields["base_name"], model=fields["model"], effort=fields["effort"], patch_title=True,
                ),
            )
            return
        call_id = existing_call_id or f"subagent-{child_tid}"
        title, meta = _build_subagent_activity_card_meta(
            call_id, self._session.record.cwd, agent_tid=child_tid, agent_path=fields["agent_path"],
            nickname=fields["nickname"], model=fields["model"], effort=fields["effort"],
        )
        self._spawn_subagent_card(call_id, title, meta, thread_id=child_tid)

    def _handle_subagent_activity(self, item: Dict[str, Any]) -> None:
        fields = _extract_subagent_activity_fields(item, self._thread_id)
        if fields is None:
            return
        agent_tid = fields["agent_tid"]

        def _apply(meta: Dict[str, Any], msg: ChatMessage) -> Any:
            changed, next_status = _reduce_subagent_activity_update(
                meta, msg.status, fields, clear_current_op_on_terminal=True
            )
            return False if not changed else next_status

        if fields["act_lower"] in ("started", "interacted", "resumed"):
            with self._state_lock:
                call_id = self._subagents.get_call_id(agent_tid) if agent_tid else ""
                if not call_id:
                    call_id = str(item.get("id") or f"subagent-{agent_tid or new_id()}")
                    if agent_tid:
                        self._subagents.thread_to_call_id[agent_tid] = call_id
                msg_id = self._subagents.get_msg_id(call_id)
            if msg_id:
                self._patch_subagent_card(call_id, msg_id, _apply)
            else:
                title, meta = _build_subagent_activity_card_meta(
                    call_id, self._session.record.cwd, agent_tid=agent_tid, agent_path=fields["agent_path"],
                    act_kind=fields["act_kind"], model=fields["model"], effort=fields["effort"],
                )
                self._spawn_subagent_card(call_id, title, meta)
            self._session.set_activity("Coordinating with subagents")
            return

        if not agent_tid:
            return
        with self._state_lock:
            call_id, msg_id = self._subagents.get_by_thread(agent_tid)
        if msg_id:
            self._patch_subagent_card(call_id, msg_id, _apply)

    def _finalize_running_subagent_cards(self) -> None:
        with self._state_lock:
            msg_ids = self._subagents.unique_msg_ids()

        def _finish(meta: Dict[str, Any], msg: ChatMessage) -> Any:
            if msg.status != "running":
                return False
            meta["subagent_current_op"] = ""
            return "done"

        for msg_id in msg_ids:
            try:
                self._session.patch_message_metadata(msg_id, _finish)
            except (sqlite3.Error, OSError):
                pass

    def _merge_collab_spawn_into_existing(
        self, scoped_id: str, meta: Dict[str, Any], *, is_completed: bool, failed: bool
    ) -> bool:
        receivers = meta.get("receiver_thread_ids") if isinstance(meta.get("receiver_thread_ids"), list) else []
        with self._state_lock:
            existing_call_id, existing_msg_id = self._subagents.resolve_existing_collab(
                scoped_id, receivers, scoped_id in self._item_msgs
            )
        if not existing_msg_id:
            return False
        updated = self._patch_subagent_card(
            existing_call_id,
            existing_msg_id,
            lambda existing_meta, _msg: _merge_collab_spawn_card_meta(
                existing_meta, meta, existing_call_id=existing_call_id, is_completed=is_completed, failed=failed
            ),
        )
        return updated is not None

    def _handle_child_notification(self, method: str, notif_tid: str) -> Optional[str]:
        if method == "thread/closed":
            self._finalize_child_items(notif_tid)
            with self._state_lock:
                call_id, msg_id = self._subagents.get_by_thread(notif_tid)
            if msg_id:
                def _close_card(meta: Dict[str, Any], msg: ChatMessage) -> Any:
                    meta["subagent_current_op"] = ""
                    return "done" if msg.status == "running" else None

                self._patch_subagent_card(call_id, msg_id, _close_card)
            return None
        if method == "turn/completed":
            self._finalize_child_items(notif_tid)
            with self._state_lock:
                parent_cid = self._subagents.get_call_id(notif_tid)
            if parent_cid:
                self._update_parent_subagent_card(parent_cid, current_op="")
            return None
        if method in _IGNORED_CHILD_NOTIFICATIONS:
            return None
        with self._state_lock:
            return self._subagents.get_call_id(notif_tid) or None

    def _handle_item_started(
        self, params: Dict[str, Any], notif_tid: str, is_child_thread: bool, child_parent_call_id: str
    ) -> None:
        item = params.get("item") if isinstance(params.get("item"), dict) else {}
        itype = str(item.get("type") or "")
        if itype == "userMessage":
            return
        if itype == "contextCompaction":
            if not is_child_thread:
                self._session.set_activity("Compacting context...")
            return
        if itype == "subAgentActivity":
            if not is_child_thread:
                self._handle_subagent_activity(item)
            return
        if not is_child_thread:
            act_text = _activity_for_codex_item_started(item)
            if act_text:
                self._session.set_activity(act_text)
        raw_item_id = str(item.get("id") or params.get("itemId") or new_id())
        scoped_id = f"{notif_tid}:{raw_item_id}" if is_child_thread else raw_item_id
        kind, content, meta = _summarize_codex_item_data(
            item, cwd=self._session.record.cwd, item_id=scoped_id, allow_empty_text=False
        )
        if is_child_thread:
            child_op = _child_op_for_codex_item_started(item, content)
            if child_op:
                self._update_parent_subagent_card(child_parent_call_id, current_op=child_op)
        if kind == "skip":
            return
        if is_child_thread:
            meta["parent_tool_use_id"] = child_parent_call_id
        elif meta.get("is_subagent"):
            if self._merge_collab_spawn_into_existing(scoped_id, meta, is_completed=False, failed=False):
                return
            receivers = meta.get("receiver_thread_ids") or []
            if not receivers:
                return
            with self._state_lock:
                self._subagents.register_receivers(scoped_id, receivers)
        entry = self._ensure_item_message(
            scoped_id, kind, content, meta, status="running" if kind == "tool_use" else "streaming", is_child=is_child_thread
        )
        if meta.get("is_subagent"):
            with self._state_lock:
                self._subagents.bind(scoped_id, entry["msg_id"])

    def _handle_text_delta(
        self, method: str, params: Dict[str, Any], notif_tid: str, is_child_thread: bool, child_parent_call_id: str
    ) -> None:
        if method == "item/plan/delta":
            delta_kind, default_id = "plan", "plan_default"
        elif "reasoning" in method:
            delta_kind, default_id = "thinking", "reasoning_default"
        else:
            delta_kind, default_id = "text", "agent_default"
        raw_item_id = str(params.get("itemId") or params.get("id") or default_id)
        scoped_id = f"{notif_tid}:{raw_item_id}" if is_child_thread else raw_item_id
        delta = str(params.get("delta") or params.get("text") or "")
        if not delta:
            return
        with self._state_lock:
            already_exists = scoped_id in self._item_msgs
        if not already_exists and not delta.strip():
            return
        child_meta = {"parent_tool_use_id": child_parent_call_id} if is_child_thread else None
        entry = self._ensure_item_message(
            scoped_id, delta_kind, "", metadata=child_meta, status="streaming", is_child=is_child_thread
        )
        entry["content"] += delta
        self._session.emit_message_delta(entry["msg_id"], "content", delta, entry["content"])
        if not is_child_thread and method == "item/reasoning/summaryTextDelta":
            headline = _extract_reasoning_headline(entry["content"])
            if headline:
                self._session.set_activity(headline)

    def _handle_output_delta(
        self, method: str, params: Dict[str, Any], notif_tid: str, is_child_thread: bool, child_parent_call_id: str
    ) -> None:
        raw_item_id = str(params.get("itemId") or params.get("id") or "")
        delta = str(params.get("delta") or params.get("output") or "")
        if not raw_item_id or not delta:
            return
        scoped_id = f"{notif_tid}:{raw_item_id}" if is_child_thread else raw_item_id
        is_cmd = "command" in method
        meta: Dict[str, Any] = {"tool_name": "commandExecution" if is_cmd else "fileChange"}
        if is_child_thread:
            meta["parent_tool_use_id"] = child_parent_call_id
        entry = self._ensure_item_message(
            scoped_id, "tool_use", "Run command" if is_cmd else "Edit files", metadata=meta, status="running", is_child=is_child_thread
        )
        capped_output, truncated = _truncate_tool_output(str(entry["metadata"].get("output") or "") + delta)
        entry["metadata"]["output"] = capped_output
        if truncated:
            entry["metadata"]["output_truncated"] = True
        now = time.monotonic()
        should_flush = (now - float(entry.get("last_output_flush") or 0.0)) >= 0.25
        if should_flush:
            entry["last_output_flush"] = now
        self._session.emit_message_delta(
            entry["msg_id"], "output", delta, capped_output,
            persist_now=should_flush, output_truncated=bool(entry["metadata"].get("output_truncated")),
        )

    def _handle_item_completed(
        self, params: Dict[str, Any], notif_tid: str, is_child_thread: bool, child_parent_call_id: str
    ) -> None:
        item = params.get("item") if isinstance(params.get("item"), dict) else {}
        itype = str(item.get("type") or "")
        if itype == "userMessage":
            return
        if itype == "contextCompaction":
            if not is_child_thread:
                self._append_notice("Context compacted", "compaction")
            return
        if itype == "subAgentActivity":
            if not is_child_thread:
                self._handle_subagent_activity(item)
            return
        raw_item_id = str(item.get("id") or params.get("itemId") or new_id())
        scoped_id = f"{notif_tid}:{raw_item_id}" if is_child_thread else raw_item_id
        with self._state_lock:
            has_existing = scoped_id in self._item_msgs
        kind, content, meta = _summarize_codex_item_data(
            item, cwd=self._session.record.cwd, item_id=scoped_id, allow_empty_text=has_existing, is_completed=True
        )
        if kind == "skip":
            return
        if is_child_thread:
            meta["parent_tool_use_id"] = child_parent_call_id
            if itype == "agentMessage" and content.strip():
                self._update_parent_subagent_card(child_parent_call_id, last_message=_compact_single_line(content, limit=120))
        failed = _is_codex_item_failed(item, meta)
        if not is_child_thread and meta.get("is_subagent"):
            if self._merge_collab_spawn_into_existing(scoped_id, meta, is_completed=True, failed=failed):
                with self._state_lock:
                    self._item_msgs.pop(scoped_id, None)
                    self._child_item_keys.discard(scoped_id)
                return
            receivers = meta.get("receiver_thread_ids") or []
            if receivers:
                with self._state_lock:
                    self._subagents.register_receivers(scoped_id, receivers)
        final_status = "error" if failed else "done"
        with self._state_lock:
            existing = self._item_msgs.pop(scoped_id, None)
            self._child_item_keys.discard(scoped_id)
        if existing is not None:
            merged_meta = _merge_codex_completed_item_meta(existing["metadata"], meta)
            if not failed and merged_meta.get("is_subagent") and not _is_subagent_spawn_settled(merged_meta):
                final_status = "running"
            self._session.update_message(
                existing["msg_id"], content=content or existing["content"], metadata=merged_meta, status=final_status
            )
            msg_id, final_meta = existing["msg_id"], merged_meta
        else:
            if not failed and meta.get("is_subagent") and not _is_subagent_spawn_settled(meta):
                final_status = "running"
            msg = self._session.append_message(
                role="assistant", kind=kind, content=content, metadata=meta, status=final_status
            )
            msg_id, final_meta = msg.id, meta
        if final_meta.get("is_subagent"):
            with self._state_lock:
                self._subagents.bind(scoped_id, msg_id)

    def _handle_turn_completed(self, params: Dict[str, Any]) -> None:
        with self._state_lock:
            parent_keys = [k for k in self._item_msgs if k not in self._child_item_keys]
            open_items = [self._item_msgs.pop(k) for k in parent_keys]
            self._turn_id, self._active_user_msg_id, self._active_turn_token = None, None, None
            started_at, self._turn_started_at = self._turn_started_at, None
            last_usage, self._last_token_usage = dict(self._last_token_usage), {}
            self._approval_rpc_ids.clear()
        self._finalize_item_entries(open_items)
        duration_ms = int(round((time.monotonic() - started_at) * 1000)) if started_at is not None else None
        turn = params.get("turn") if isinstance(params.get("turn"), dict) else params
        t_status = str(turn.get("status") or "completed")
        is_interrupted, is_error = t_status == "interrupted", t_status in ("failed", "error")
        if is_interrupted or is_error:
            self._finalize_running_subagent_cards()
        err_obj = turn.get("error")
        if is_error and err_obj:
            err_msg = str(err_obj.get("message") if isinstance(err_obj, dict) else err_obj).strip()
            last_msg = self._session.store.get_last_chat_message(self._session.record.id)
            if err_msg and (last_msg is None or last_msg.content.strip() != err_msg):
                self._session.append_message(role="assistant", kind="error", content=err_msg, status="error")
        usage = turn.get("usage") if isinstance(turn.get("usage"), dict) else {}
        if not usage and last_usage:
            usage = last_usage
        summary_content = _format_turn_summary_content(
            duration_ms, is_interrupted=is_interrupted, is_error=is_error, fail_overrides_stats=True
        )
        summary_meta: Dict[str, Any] = {
            "status": t_status, "usage": usage, "thread_id": self._thread_id,
            "is_error": is_error, "is_interrupted": is_interrupted,
        }
        if duration_ms is not None:
            summary_meta["duration_ms"] = duration_ms
        self._session.append_message(
            role="system", kind="turn_summary", content=summary_content,
            metadata=summary_meta, status="error" if is_error else "done",
        )
        self._session.clear_pending_approvals()
        self._session.set_status(SessionStatus.IDLE)

    def _handle_notification(self, method: str, params: Dict[str, Any]) -> None:
        if method == "thread/started":
            thread = params.get("thread") if isinstance(params.get("thread"), dict) else {}
            self._handle_subagent_thread_started(thread)
            return
        raw_tid = params.get("threadId")
        if not isinstance(raw_tid, str) and isinstance(params.get("thread"), dict):
            raw_tid = params["thread"].get("id")
        notif_tid = raw_tid.strip() if isinstance(raw_tid, str) else ""
        is_child_thread = bool(notif_tid and self._thread_id and notif_tid != self._thread_id)
        child_parent_call_id = ""
        if is_child_thread:
            resolved_parent = self._handle_child_notification(method, notif_tid)
            if not resolved_parent:
                return
            child_parent_call_id = resolved_parent
        elif method == "thread/closed":
            return

        if method == "turn/started":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            tid = turn.get("id") or params.get("turnId")
            with self._state_lock:
                self._turn_started_at = time.monotonic()
                if isinstance(tid, str) and tid:
                    self._turn_id = tid
            if isinstance(tid, str) and tid:
                self._record_user_turn_id(tid)
            self._session.set_status(SessionStatus.RUNNING)
        elif method == "thread/name/updated":
            name = params.get("name") or params.get("title")
            if isinstance(name, str) and name.strip() and self._session.record.title_source != "user":
                self._session.update_title(name.strip(), source="auto")
        elif method == "turn/plan/updated":
            explanation = params.get("explanation")
            self._session.set_todos(
                _normalize_todos(params.get("plan")), explanation=explanation if isinstance(explanation, str) else None
            )
        elif method == "thread/tokenUsage/updated":
            usage_summary, used_tokens, cw_int = _parse_codex_token_usage(params)
            if usage_summary:
                with self._state_lock:
                    self._last_token_usage = usage_summary
            if cw_int > 0:
                self._session.set_context_usage(_build_context_usage(used_tokens, cw_int))
        elif method == "thread/compacted":
            self._append_notice("Context compacted", "compaction")
        elif method == "item/started":
            self._handle_item_started(params, notif_tid, is_child_thread, child_parent_call_id)
        elif method in _TEXT_DELTA_METHODS:
            self._handle_text_delta(method, params, notif_tid, is_child_thread, child_parent_call_id)
        elif method in ("item/commandExecution/outputDelta", "item/fileChange/outputDelta"):
            self._handle_output_delta(method, params, notif_tid, is_child_thread, child_parent_call_id)
        elif method == "item/completed":
            self._handle_item_completed(params, notif_tid, is_child_thread, child_parent_call_id)
        elif method == "turn/completed":
            self._handle_turn_completed(params)
        elif method == "error":
            err_msg = (
                params.get("message")
                or (params.get("error", {}).get("message") if isinstance(params.get("error"), dict) else None)
                or json.dumps(params, separators=(",", ":"))
            )
            if params.get("willRetry"):
                self._append_notice(f"Retrying: {err_msg}", "retry")
            else:
                self._session.append_message(role="assistant", kind="error", content=str(err_msg), status="error")

    def _handle_server_request(self, rpc_id: Any, method: str, params: Dict[str, Any]) -> None:
        if self._session.record.aside_anchor_session_id:
            if method == "item/tool/requestUserInput" or "requestUserInput" in method:
                result_obj: Dict[str, Any] = {"answers": {}}
            elif "permissions" in method:
                result_obj = {"permissions": {}, "scope": "turn"}
            else:
                result_obj = {"decision": "decline"}
            try:
                self._write_json({"jsonrpc": "2.0", "id": rpc_id, "result": result_obj})
            except _AppServerUnavailableError:
                pass
            return
        req_id = f"rpc-{rpc_id}"
        if method == "item/tool/requestUserInput" or "requestUserInput" in method:
            questions = _normalize_questions(params.get("questions"))
            with self._state_lock:
                self._approval_rpc_ids[req_id] = {"rpc_id": rpc_id, "kind": "question", "questions": questions}
            tool_name, title, kind, allow_session_supported = "requestUserInput", "Question", "question", False
            summary = questions[0]["question"] if questions else "Waiting for your input"
        else:
            entry: Dict[str, Any] = {"rpc_id": rpc_id, "kind": "approval", "method": method}
            if "permissions" in method:
                entry["kind"] = "permissions"
                raw_perms = params.get("permissions")
                entry["permissions"] = copy.deepcopy(raw_perms) if isinstance(raw_perms, dict) else {}
            with self._state_lock:
                self._approval_rpc_ids[req_id] = entry
            tool_name, title, allow_session_supported, reason = _classify_codex_approval_request(method, params)
            kind, questions = "approval", []
            summary = reason or _summarize_tool_call(tool_name, params, cwd=self._session.record.cwd)
        self._session.register_approval(
            PendingApproval(
                request_id=req_id,
                session_id=self._session.record.id,
                tool_name=tool_name,
                title=title,
                summary=summary,
                input=params,
                status="pending",
                created_at=utc_now_iso(),
                kind=kind,
                questions=questions,
                allow_session_supported=allow_session_supported,
            )
        )

    def _read_stdout(self, proc: subprocess.Popen[str]) -> None:
        if proc.stdout is None:
            return
        try:
            for obj in _iter_json_stream(proc.stdout, self._stop_event):
                has_id = "id" in obj and obj["id"] is not None
                has_method = isinstance(obj.get("method"), str)
                if has_id and not has_method:
                    with self._rpc_lock:
                        waiter = self._pending_rpc.get(obj["id"])
                    if waiter is not None:
                        ev, box = waiter
                        if "error" in obj:
                            box["error"] = obj["error"]
                        else:
                            box["result"] = obj.get("result")
                        ev.set()
                elif has_id and has_method:
                    params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
                    self._handle_server_request(obj["id"], obj["method"], params)
                elif has_method:
                    params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
                    self._handle_notification(obj["method"], params)
        finally:
            self._wake_pending_rpcs()
            with self._state_lock:
                open_items = list(self._item_msgs.values())
                self._item_msgs.clear()
                self._child_item_keys.clear()
                is_current = self._proc is proc
                if is_current:
                    self._approval_rpc_ids.clear()
            self._finalize_item_entries(open_items, ignore_errors=True)
            self._finalize_running_subagent_cards()
            exit_code, err_text = _finalize_pipe_process(
                proc, self._write_lock, self._stop_event, self._stderr_thread,
                self._state_lock, self._stderr_tail, should_notify=self._handshake_done and is_current,
            )
            if not self._stop_event.is_set() and self._handshake_done and is_current:
                self._session.on_adapter_exit(self, exit_code, err_text)


def fork_codex_thread(
    cwd: str,
    source_thread_id: str,
    permission_mode: str = PermissionMode.FULL.value,
    model: str = "",
    last_turn_id: Optional[str] = None,
    env_overrides: Optional[Dict[str, str]] = None,
    is_aside: bool = False,
) -> str:
    codex_bin = resolve_binary("codex")
    if not codex_bin:
        raise ValidationError("Executable not found on PATH: codex")
    approval_policy, sandbox = _codex_permission_policy(permission_mode, is_aside=is_aside)
    fork_params: Dict[str, Any] = {
        "threadId": source_thread_id,
        "cwd": cwd,
        "approvalPolicy": approval_policy,
        "sandbox": sandbox,
    }
    if model:
        fork_params["model"] = model
    if last_turn_id:
        fork_params["lastTurnId"] = last_turn_id
    try:
        res = _run_codex_app_server_rpc(
            codex_bin, "thread/fork", fork_params, cwd=cwd, env_overrides=env_overrides, timeout=8.0
        )
    except _AppServerRpcError as exc:
        raise ValidationError(f"Codex fork failed: {exc}") from exc
    except _AppServerUnavailableError as exc:
        raise ValidationError(str(exc)) from exc
    thread_obj = res.get("thread") if isinstance(res.get("thread"), dict) else {}
    new_thread_id = str(thread_obj.get("id") or res.get("threadId") or res.get("id") or "").strip()
    if not new_thread_id:
        raise ValidationError("Codex fork did not return a new thread ID")
    return new_thread_id


__all__ = ["CodexAppServerAdapter", "fork_codex_thread"]
