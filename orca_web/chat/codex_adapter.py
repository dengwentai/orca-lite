from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from .. import __version__
from ..models import (
    Attachment,
    ConflictError,
    NotFoundError,
    PendingApproval,
    PermissionMode,
    SessionStatus,
    ValidationError,
    resolve_binary,
    utc_now_iso,
)
from .common import (
    _AppServerRpcError,
    _AppServerUnavailableError,
    _BaseChatAdapter,
    _COLLAB_ACTION_LABELS,
    _build_tool_metadata,
    _close_proc_pipes,
    _compact_single_line,
    _drain_stderr_stream,
    _extract_reasoning_headline,
    _extract_text_blocks,
    _iter_json_stream,
    _kill_process_group,
    _new_id,
    _normalize_questions,
    _normalize_todos,
    _run_codex_app_server_rpc,
    _spawn_pipe_process,
    _stop_pipe_process,
    _summarize_codex_item_data,
    _summarize_tool_call,
    _truncate_tool_output,
    _wait_or_kill_process,
)

if TYPE_CHECKING:
    from .session import ChatSession

_DECISION_MAP = {
    "allow": "accept",
    "allow_session": "acceptForSession",
    "deny": "decline",
    "cancel": "cancel",
}


class CodexAppServerAdapter(_BaseChatAdapter):
    def __init__(
        self,
        session: ChatSession,
        env_overrides: Optional[Dict[str, str]] = None,
    ) -> None:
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
        self._item_msgs: Dict[str, Dict[str, Any]] = {}
        self._subagent_thread_to_call_id: Dict[str, str] = {}
        self._subagent_call_msg_ids: Dict[str, str] = {}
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
        mode = self._session.record.permission_mode
        if mode == PermissionMode.FULL.value:
            return "never", "danger-full-access"
        if mode == PermissionMode.PLAN.value:
            return "on-request", "read-only"
        return "on-request", "workspace-write"

    def _write_json(self, obj: Dict[str, Any]) -> None:
        raw = json.dumps(obj, separators=(",", ":")) + "\n"
        with self._write_lock:
            proc = self._proc
            if proc is None or proc.stdin is None or proc.poll() is not None:
                raise _AppServerUnavailableError("codex app-server is not running")
            try:
                proc.stdin.write(raw)
                proc.stdin.flush()
            except OSError as exc:
                raise _AppServerUnavailableError(f"Failed writing to codex app-server: {exc}") from exc

    def _rpc_call(self, method: str, params: Dict[str, Any], timeout: float = 10.0) -> Dict[str, Any]:
        ev = threading.Event()
        box: Dict[str, Any] = {}
        with self._rpc_lock:
            req_id = self._next_rpc_id
            self._next_rpc_id += 1
            self._pending_rpc[req_id] = (ev, box)
        try:
            self._write_json({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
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
            self._proc = _spawn_pipe_process(
                [codex_bin, "app-server"], self._session.record.cwd, self._env_overrides
            )
        except OSError as exc:
            raise _AppServerUnavailableError(f"Failed launching codex app-server: {exc}") from exc

        sid = self._session.record.id
        self._reader_thread = threading.Thread(target=self._read_stdout, name=f"orca-codex-out-{sid}", daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, name=f"orca-codex-err-{sid}", daemon=True)
        self._reader_thread.start()
        self._stderr_thread.start()

        try:
            init_params = {
                "clientInfo": {"name": "orca_web", "title": "Orca Web", "version": __version__},
                "capabilities": {"experimentalApi": True},
            }
            self._rpc_call("initialize", init_params, timeout=6.0)
            self._write_json({"jsonrpc": "2.0", "method": "initialized", "params": {}})

            rec = self._session.record
            approval_policy, sandbox = self._permission_policy()
            base_params: Dict[str, Any] = {"cwd": rec.cwd, "approvalPolicy": approval_policy, "sandbox": sandbox}
            if rec.model:
                base_params["model"] = rec.model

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
                    provider_session_id=thread_id or None,
                    resolved_model=model or None,
                )
            self._handshake_done = True
        except Exception:
            self.stop()
            raise

    def _record_user_turn_id(self, turn_id: str) -> None:
        if not turn_id:
            return
        with self._state_lock:
            msg_id = self._active_user_msg_id
        if not msg_id:
            return
        existing = self._session.store.get_chat_message(msg_id)
        if existing is None or existing.metadata.get("turn_id") == turn_id:
            return
        meta = dict(existing.metadata)
        meta["turn_id"] = turn_id
        self._session.update_message(msg_id, metadata=meta)

    def _build_input_items(
        self,
        text: str,
        attachments: Optional[List[Attachment]] = None,
    ) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        if text:
            items.append({"type": "text", "text": text})
        for att in attachments or []:
            items.append({"type": "localImage", "path": att.disk_path})
        return items

    def send_user_message(
        self,
        text: str,
        user_msg_id: Optional[str] = None,
        attachments: Optional[List[Attachment]] = None,
    ) -> None:
        if not self.is_alive():
            self.start()
        with self._state_lock:
            self._active_user_msg_id = user_msg_id
        approval_policy, sandbox = self._permission_policy()
        params: Dict[str, Any] = {
            "threadId": self._thread_id,
            "input": self._build_input_items(text, attachments),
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
            raise ValidationError(str(exc)) from exc
        turn_obj = res.get("turn") if isinstance(res.get("turn"), dict) else {}
        turn_id = turn_obj.get("id") or res.get("turnId") or res.get("id")
        if isinstance(turn_id, str) and turn_id:
            with self._state_lock:
                self._turn_id = turn_id
            self._record_user_turn_id(turn_id)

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
            "input": self._build_input_items(text, attachments),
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
            self._subagent_thread_to_call_id.clear()
            self._subagent_call_msg_ids.clear()
            self._turn_id = None
            self._active_user_msg_id = None
        return True

    def resolve_approval(
        self,
        request_id: str,
        decision: str,
        message: str = "",
        answers: Optional[Dict[str, Any]] = None,
    ) -> None:
        with self._state_lock:
            entry = self._approval_rpc_ids.get(request_id)
        if entry is None:
            raise NotFoundError(f"Approval request not found: {request_id}")
        rpc_id = entry["rpc_id"]
        kind = str(entry.get("kind") or "approval")
        if kind == "question":
            if decision in ("deny", "cancel"):
                result_obj: Dict[str, Any] = {"answers": {}}
            else:
                questions = entry.get("questions") if isinstance(entry.get("questions"), list) else []
                raw_answers = answers if isinstance(answers, dict) else {}
                formatted: Dict[str, Dict[str, List[str]]] = {}
                for q in questions:
                    if not isinstance(q, dict):
                        continue
                    qid = str(q.get("id") or "")
                    qtext = str(q.get("question") or "")
                    val: Any = None
                    if qid and qid in raw_answers:
                        val = raw_answers[qid]
                    elif qtext and qtext in raw_answers:
                        val = raw_answers[qtext]
                    if val is not None and qid:
                        if isinstance(val, list):
                            vals = [str(x) for x in val if x is not None and str(x)]
                        else:
                            s = str(val)
                            vals = [s] if s else []
                        formatted[qid] = {"answers": vals}
                known_keys = {
                    str(q.get("id") or "") for q in questions if isinstance(q, dict)
                } | {
                    str(q.get("question") or "") for q in questions if isinstance(q, dict)
                }
                for key, val in raw_answers.items():
                    if val is None:
                        continue
                    key_str = str(key)
                    if key_str not in formatted and key_str not in known_keys:
                        if isinstance(val, list):
                            vals = [str(x) for x in val if x is not None and str(x)]
                        else:
                            s = str(val)
                            vals = [s] if s else []
                        formatted[key_str] = {"answers": vals}
                result_obj = {"answers": formatted}
        else:
            mapped = _DECISION_MAP.get(decision, "decline")
            result_obj = {"decision": mapped}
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
                self._rpc_call("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=3.0)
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
        proc = self._proc
        if proc is None:
            return None
        code = _stop_pipe_process(proc, self._write_lock, self._reader_thread, self._stderr_thread)
        self._proc = None
        return code

    def _wake_pending_rpcs(self) -> None:
        with self._rpc_lock:
            pending = list(self._pending_rpc.values())
            self._pending_rpc.clear()
        for ev, box in pending:
            box["closed"] = True
            ev.set()

    def _read_stderr(self) -> None:
        proc = self._proc
        if proc is not None:
            _drain_stderr_stream(proc.stderr, self._stderr_tail, self._state_lock)

    def _ensure_item_message(
        self,
        item_id: str,
        kind: str,
        initial_content: str = "",
        metadata: Optional[Dict[str, Any]] = None,
        status: str = "streaming",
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
        return entry

    def _finalize_child_items(self, child_tid: str) -> None:
        prefix = f"{child_tid}:"
        with self._state_lock:
            child_keys = [k for k in self._item_msgs if k.startswith(prefix)]
            child_entries = [self._item_msgs.pop(k) for k in child_keys]
        for entry in child_entries:
            self._session.update_message(
                entry["msg_id"],
                content=entry["content"],
                metadata=entry["metadata"],
                status="done",
            )

    def _update_parent_subagent_card(
        self,
        call_id: str,
        *,
        current_op: Optional[str] = None,
        last_message: Optional[str] = None,
    ) -> None:
        with self._state_lock:
            msg_id = self._subagent_call_msg_ids.get(call_id)
        if not msg_id:
            return
        existing = self._session.store.get_chat_message(msg_id)
        if existing is None:
            return
        meta = dict(existing.metadata)
        changed = False
        if current_op is not None and meta.get("subagent_current_op") != current_op:
            meta["subagent_current_op"] = current_op
            changed = True
        if last_message is not None and meta.get("subagent_last_message") != last_message:
            meta["subagent_last_message"] = last_message
            changed = True
        if not changed:
            return
        with self._state_lock:
            live_entry = self._item_msgs.get(call_id)
            if live_entry is not None:
                live_entry["metadata"] = dict(meta)
        self._session.update_message(msg_id, metadata=meta)

    def _handle_subagent_thread_started(self, thread: Dict[str, Any]) -> None:
        child_tid = str(thread.get("id") or "").strip()
        if not child_tid or (self._thread_id and child_tid == self._thread_id):
            return
        source = thread.get("source")
        if not isinstance(source, dict):
            return
        sub_agent = source.get("subAgent") or source.get("sub_agent")
        if not isinstance(sub_agent, dict):
            return
        thread_spawn = sub_agent.get("thread_spawn") or sub_agent.get("threadSpawn")
        if not isinstance(thread_spawn, dict):
            return
        agent_path = str(
            thread.get("agentPath")
            or thread.get("agent_path")
            or thread_spawn.get("agent_path")
            or thread_spawn.get("agentPath")
            or ""
        ).strip()
        if agent_path == "/root":
            return
        nickname = str(
            thread.get("agentNickname")
            or thread.get("agent_nickname")
            or thread_spawn.get("agent_nickname")
            or thread_spawn.get("agentNickname")
            or ""
        ).strip()
        model = str(thread.get("model") or thread_spawn.get("model") or "").strip()
        effort = str(
            thread.get("reasoningEffort")
            or thread.get("reasoning_effort")
            or thread_spawn.get("reasoning_effort")
            or thread_spawn.get("reasoningEffort")
            or ""
        ).strip()
        base_name = agent_path.rsplit("/", 1)[-1].strip() if agent_path else ""
        role = nickname or base_name or "Subagent"
        title = nickname or base_name or agent_path or "Subagent"

        with self._state_lock:
            existing_call_id = self._subagent_thread_to_call_id.get(child_tid)
            existing_msg_id = self._subagent_call_msg_ids.get(existing_call_id) if existing_call_id else None

        if existing_msg_id:
            existing = self._session.store.get_chat_message(existing_msg_id)
            if existing is None:
                return
            meta = dict(existing.metadata)
            changed = False
            if agent_path and not meta.get("subagent_path"):
                meta["subagent_path"] = agent_path
                changed = True
            if (nickname or base_name) and meta.get("subagent_role") in ("", "Spawn", "Subagent"):
                meta["subagent_role"] = role
                changed = True
            if (nickname or base_name) and meta.get("subagent_title") in ("", "Spawn subagent", "Subagent"):
                meta["subagent_title"] = title
                changed = True
            if model and not meta.get("subagent_model"):
                meta["subagent_model"] = model
                changed = True
            if effort and not meta.get("subagent_effort"):
                meta["subagent_effort"] = effort
                changed = True
            if changed:
                with self._state_lock:
                    live_entry = self._item_msgs.get(existing_call_id) if existing_call_id else None
                    if live_entry is not None:
                        live_entry["metadata"] = dict(meta)
                self._session.update_message(existing_msg_id, metadata=meta)
            return

        call_id = existing_call_id or f"subagent-{child_tid}"
        tool_input: Dict[str, Any] = {"agentThreadId": child_tid}
        if agent_path:
            tool_input["agentPath"] = agent_path
        if nickname:
            tool_input["agentNickname"] = nickname
        if model:
            tool_input["model"] = model
        if effort:
            tool_input["reasoningEffort"] = effort
        extra: Dict[str, Any] = {
            "tool_use_id": call_id,
            "item_id": call_id,
            "is_subagent": True,
            "subagent_action": "spawn",
            "subagent_role": role,
            "subagent_title": title,
            "receiver_thread_ids": [child_tid],
            "subagent_activity": "started",
        }
        if agent_path:
            extra["subagent_path"] = agent_path
        if model:
            extra["subagent_model"] = model
        if effort:
            extra["subagent_effort"] = effort
        meta = _build_tool_metadata("subAgentActivity", tool_input, self._session.record.cwd, title, extra)
        msg = self._session.append_message(
            role="assistant", kind="tool_use", content=title, metadata=meta, status="running"
        )
        with self._state_lock:
            self._subagent_thread_to_call_id[child_tid] = call_id
            self._subagent_call_msg_ids[call_id] = msg.id

    def _handle_subagent_activity(self, item: Dict[str, Any]) -> None:
        agent_tid = str(item.get("agentThreadId") or item.get("agent_thread_id") or "").strip()
        agent_path = str(item.get("agentPath") or item.get("agent_path") or "").strip()
        if agent_path == "/root" or (agent_tid and self._thread_id and agent_tid == self._thread_id):
            return
        act_kind = str(item.get("kind") or "").strip()
        act_lower = act_kind.lower()
        model = str(item.get("model") or "").strip()
        effort = str(item.get("reasoningEffort") or item.get("reasoning_effort") or "").strip()
        agent_name = agent_path.rsplit("/", 1)[-1].strip() if agent_path else ""
        role = agent_name or "Subagent"
        title = agent_name or agent_path or "Subagent"

        if act_lower in ("started", "interacted", "resumed"):
            with self._state_lock:
                call_id = self._subagent_thread_to_call_id.get(agent_tid) if agent_tid else None
                if not call_id:
                    call_id = str(item.get("id") or f"subagent-{agent_tid or _new_id()}")
                    if agent_tid:
                        self._subagent_thread_to_call_id[agent_tid] = call_id
                msg_id = self._subagent_call_msg_ids.get(call_id)
            if msg_id:
                existing = self._session.store.get_chat_message(msg_id)
                if existing is not None:
                    if act_lower == "started" and existing.status in ("done", "error"):
                        return
                    meta = dict(existing.metadata)
                    meta["subagent_activity"] = act_lower
                    if agent_path and not meta.get("subagent_path"):
                        meta["subagent_path"] = agent_path
                    if agent_name and meta.get("subagent_role") in ("", "Spawn", "Subagent"):
                        meta["subagent_role"] = agent_name
                    if model and not meta.get("subagent_model"):
                        meta["subagent_model"] = model
                    if effort and not meta.get("subagent_effort"):
                        meta["subagent_effort"] = effort
                    if agent_tid:
                        rids = list(meta.get("receiver_thread_ids") or [])
                        if agent_tid not in rids:
                            rids.append(agent_tid)
                            meta["receiver_thread_ids"] = rids
                    with self._state_lock:
                        live_entry = self._item_msgs.get(call_id)
                        if live_entry is not None:
                            live_entry["metadata"] = dict(meta)
                    self._session.update_message(msg_id, metadata=meta, status="running")
            else:
                tool_input: Dict[str, Any] = {"kind": act_kind}
                if agent_tid:
                    tool_input["agentThreadId"] = agent_tid
                if agent_path:
                    tool_input["agentPath"] = agent_path
                if model:
                    tool_input["model"] = model
                if effort:
                    tool_input["reasoningEffort"] = effort
                extra: Dict[str, Any] = {
                    "tool_use_id": call_id,
                    "item_id": call_id,
                    "is_subagent": True,
                    "subagent_action": "spawn",
                    "subagent_role": role,
                    "subagent_title": title,
                    "subagent_activity": act_lower,
                }
                if agent_path:
                    extra["subagent_path"] = agent_path
                if model:
                    extra["subagent_model"] = model
                if effort:
                    extra["subagent_effort"] = effort
                if agent_tid:
                    extra["receiver_thread_ids"] = [agent_tid]
                meta = _build_tool_metadata("subAgentActivity", tool_input, self._session.record.cwd, title, extra)
                msg = self._session.append_message(
                    role="assistant", kind="tool_use", content=title, metadata=meta, status="running"
                )
                with self._state_lock:
                    self._subagent_call_msg_ids[call_id] = msg.id
            self._session.set_activity("Coordinating with subagents")
            return

        if not agent_tid:
            return
        with self._state_lock:
            call_id = self._subagent_thread_to_call_id.get(agent_tid)
            msg_id = self._subagent_call_msg_ids.get(call_id) if call_id else None
        if not msg_id:
            return
        existing = self._session.store.get_chat_message(msg_id)
        if existing is None:
            return
        meta = dict(existing.metadata)
        if act_kind:
            meta["subagent_activity"] = act_kind
        if agent_path and not meta.get("subagent_path"):
            meta["subagent_path"] = agent_path
        if agent_name and meta.get("subagent_role") in ("", "Spawn", "Subagent"):
            meta["subagent_role"] = agent_name
        if model and not meta.get("subagent_model"):
            meta["subagent_model"] = model
        if effort and not meta.get("subagent_effort"):
            meta["subagent_effort"] = effort
        next_status: Optional[str] = None
        if act_lower in ("completed", "failed", "interrupted", "stopped", "cancelled"):
            meta["subagent_current_op"] = ""
            next_status = "error" if act_lower == "failed" else "done"
        with self._state_lock:
            live_entry = self._item_msgs.get(call_id) if call_id else None
            if live_entry is not None:
                live_entry["metadata"] = dict(meta)
        self._session.update_message(msg_id, metadata=meta, status=next_status)

    def _finalize_running_subagent_cards(self) -> None:
        with self._state_lock:
            msg_ids = list(dict.fromkeys(self._subagent_call_msg_ids.values()))
        for msg_id in msg_ids:
            try:
                existing = self._session.store.get_chat_message(msg_id)
                if existing is not None and existing.status == "running":
                    meta = dict(existing.metadata)
                    meta["subagent_current_op"] = ""
                    self._session.update_message(msg_id, metadata=meta, status="done")
            except Exception:
                pass

    @staticmethod
    def _is_subagent_spawn_settled(meta: Dict[str, Any]) -> bool:
        act = str(meta.get("subagent_activity") or "").strip().lower()
        if act in ("completed", "failed", "interrupted", "stopped", "cancelled"):
            return True
        states = meta.get("subagent_states") if isinstance(meta.get("subagent_states"), list) else []
        if states:
            return all(
                str(st.get("status") or "").strip().lower()
                not in ("", "running", "inprogress", "in_progress", "pending")
                for st in states
                if isinstance(st, dict)
            )
        return not meta.get("receiver_thread_ids")

    def _merge_collab_spawn_into_existing(
        self,
        scoped_id: str,
        meta: Dict[str, Any],
        *,
        is_completed: bool,
        failed: bool,
    ) -> bool:
        receivers = meta.get("receiver_thread_ids") if isinstance(meta.get("receiver_thread_ids"), list) else []
        with self._state_lock:
            existing_call_id = ""
            existing_msg_id = ""
            for tid in receivers:
                cid = self._subagent_thread_to_call_id.get(tid)
                if cid and cid != scoped_id:
                    mid = self._subagent_call_msg_ids.get(cid)
                    if mid:
                        existing_call_id = cid
                        existing_msg_id = mid
                        break
            if not existing_msg_id and scoped_id not in self._item_msgs:
                aliased_mid = self._subagent_call_msg_ids.get(scoped_id)
                if aliased_mid:
                    existing_msg_id = aliased_mid
                    for tid in receivers:
                        cid = self._subagent_thread_to_call_id.get(tid)
                        if cid:
                            existing_call_id = cid
                            break
            if existing_msg_id and existing_call_id:
                for tid in receivers:
                    self._subagent_thread_to_call_id.setdefault(tid, existing_call_id)
                self._subagent_call_msg_ids[scoped_id] = existing_msg_id
        if not existing_msg_id:
            return False
        existing = self._session.store.get_chat_message(existing_msg_id)
        if existing is None:
            return False
        merged = dict(existing.metadata)
        if meta.get("subagent_prompt"):
            merged["subagent_prompt"] = meta["subagent_prompt"]
        if meta.get("subagent_model") and not merged.get("subagent_model"):
            merged["subagent_model"] = meta["subagent_model"]
        if meta.get("subagent_effort") and not merged.get("subagent_effort"):
            merged["subagent_effort"] = meta["subagent_effort"]
        if receivers:
            rids = list(merged.get("receiver_thread_ids") or [])
            for tid in receivers:
                if tid not in rids:
                    rids.append(tid)
            merged["receiver_thread_ids"] = rids
        if meta.get("subagent_states"):
            merged["subagent_states"] = meta["subagent_states"]
        if meta.get("output"):
            merged["output"] = meta["output"]
        if existing_call_id:
            merged["tool_use_id"] = existing_call_id
            merged["item_id"] = existing_call_id
        next_status: Optional[str] = None
        if failed:
            next_status = "error"
        elif is_completed:
            states = meta.get("subagent_states") if isinstance(meta.get("subagent_states"), list) else []
            if states and all(
                str(st.get("status") or "").strip().lower()
                not in ("", "running", "inprogress", "in_progress", "pending")
                for st in states
                if isinstance(st, dict)
            ):
                next_status = "done"
        with self._state_lock:
            live_entry = self._item_msgs.get(existing_call_id) if existing_call_id else None
            if live_entry is not None:
                live_entry["metadata"] = dict(merged)
        self._session.update_message(existing_msg_id, metadata=merged, status=next_status)
        return True

    def _activity_for_codex_item_started(self, item: Dict[str, Any]) -> str:
        itype = str(item.get("type") or "")
        if itype == "commandExecution":
            return "Running a command"
        if itype == "fileChange":
            return "Editing files"
        if itype == "webSearch":
            return "Searching the web"
        if itype in ("mcpToolCall", "dynamicToolCall"):
            tool_name = str(item.get("tool") or item.get("name") or itype)
            return f"Calling {tool_name}"
        if itype == "collabAgentToolCall":
            tool_raw = str(item.get("tool") or "").strip()
            action_key = _COLLAB_ACTION_LABELS.get(tool_raw, (tool_raw.lower(), tool_raw))[0]
            if action_key == "wait":
                return "Waiting for subagents"
            if action_key == "spawn":
                return "Coordinating with subagents"
            return ""
        if itype == "plan":
            return "Drafting plan"
        if itype == "reasoning":
            return "Thinking..."
        if itype == "contextCompaction":
            return "Compacting context..."
        return ""

    def _child_op_for_codex_item_started(self, item: Dict[str, Any], content: str) -> str:
        itype = str(item.get("type") or "")
        if itype == "reasoning":
            return "Thinking..."
        if itype == "plan":
            return "Drafting plan"
        if itype == "commandExecution":
            return _compact_single_line(content, limit=72) if content else "Running command"
        if itype == "fileChange":
            return _compact_single_line(content, limit=72) if content else "Editing files"
        if itype == "webSearch":
            return _compact_single_line(content, limit=72) if content else "Searching the web"
        if itype in ("mcpToolCall", "dynamicToolCall"):
            return _compact_single_line(content, limit=72) if content else "Calling tool"
        if itype == "imageView":
            return _compact_single_line(content, limit=72) if content else "Viewing image"
        if itype == "agentMessage":
            return ""
        return _compact_single_line(content, limit=72) if content else ""

    def _summarize_codex_item(
        self,
        item: Dict[str, Any],
        item_id: str = "",
        allow_empty_text: bool = False,
        is_completed: bool = False,
    ) -> Tuple[str, str, Dict[str, Any]]:
        return _summarize_codex_item_data(
            item,
            cwd=self._session.record.cwd,
            item_id=item_id,
            allow_empty_text=allow_empty_text,
            is_completed=is_completed,
        )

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

        if method == "thread/closed":
            if is_child_thread:
                self._finalize_child_items(notif_tid)
                with self._state_lock:
                    call_id = self._subagent_thread_to_call_id.get(notif_tid, "")
                    msg_id = self._subagent_call_msg_ids.get(call_id) if call_id else None
                if msg_id:
                    existing = self._session.store.get_chat_message(msg_id)
                    if existing is not None:
                        meta = dict(existing.metadata)
                        meta["subagent_current_op"] = ""
                        next_status = "done" if existing.status == "running" else None
                        with self._state_lock:
                            live_entry = self._item_msgs.get(call_id) if call_id else None
                            if live_entry is not None:
                                live_entry["metadata"] = dict(meta)
                        self._session.update_message(msg_id, metadata=meta, status=next_status)
            return

        child_parent_call_id = ""
        if is_child_thread:
            if method == "turn/completed":
                self._finalize_child_items(notif_tid)
                with self._state_lock:
                    parent_cid = self._subagent_thread_to_call_id.get(notif_tid, "")
                if parent_cid:
                    self._update_parent_subagent_card(parent_cid, current_op="")
                return
            with self._state_lock:
                child_parent_call_id = self._subagent_thread_to_call_id.get(notif_tid, "")
            if method in (
                "turn/started",
                "thread/name/updated",
                "thread/tokenUsage/updated",
                "turn/plan/updated",
                "thread/compacted",
                "error",
            ):
                return
            if not child_parent_call_id:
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
            return

        if method == "thread/name/updated":
            name = params.get("name") or params.get("title")
            if isinstance(name, str) and name.strip() and self._session.record.title_source != "user":
                self._session.update_title(name.strip(), source="auto")
            return

        if method == "turn/plan/updated":
            todos = _normalize_todos(params.get("plan"))
            explanation = params.get("explanation")
            self._session.set_todos(todos, explanation=explanation if isinstance(explanation, str) else None)
            return

        if method == "thread/tokenUsage/updated":
            tu = params.get("tokenUsage") if isinstance(params.get("tokenUsage"), dict) else params
            last_u = tu.get("last") if isinstance(tu.get("last"), dict) else {}
            total_u = tu.get("total") if isinstance(tu.get("total"), dict) else {}
            ctx_window = tu.get("modelContextWindow") or tu.get("contextWindow") or 0
            used_tokens = last_u.get("totalTokens")
            if used_tokens is None:
                used_tokens = total_u.get("totalTokens")
            if used_tokens is None:
                used_tokens = int(last_u.get("inputTokens") or 0) + int(last_u.get("outputTokens") or 0)
            usage_summary = dict(last_u) if last_u else (dict(total_u) if total_u else {})
            if usage_summary:
                with self._state_lock:
                    self._last_token_usage = usage_summary
            if isinstance(ctx_window, (int, float)) and ctx_window > 0:
                used_int = int(used_tokens or 0)
                cw_int = int(ctx_window)
                pct = min(100.0, round((used_int / cw_int) * 100.0, 1))
                self._session.set_context_usage(
                    {
                        "used_tokens": used_int,
                        "context_window": cw_int,
                        "percent": pct,
                    }
                )
            return

        if method == "thread/compacted":
            self._session.append_message(
                role="system",
                kind="notice",
                content="Context compacted",
                metadata={"notice_kind": "compaction"},
                status="done",
            )
            return

        if method == "item/started":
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
                act_text = self._activity_for_codex_item_started(item)
                if act_text:
                    self._session.set_activity(act_text)
            raw_item_id = str(item.get("id") or params.get("itemId") or _new_id())
            scoped_id = f"{notif_tid}:{raw_item_id}" if is_child_thread else raw_item_id
            kind, content, meta = self._summarize_codex_item(item, item_id=scoped_id, allow_empty_text=False)
            if is_child_thread:
                child_op = self._child_op_for_codex_item_started(item, content)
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
                    for tid in receivers:
                        self._subagent_thread_to_call_id.setdefault(tid, scoped_id)
            entry = self._ensure_item_message(
                scoped_id, kind, content, meta, status="running" if kind == "tool_use" else "streaming"
            )
            if meta.get("is_subagent"):
                with self._state_lock:
                    self._subagent_call_msg_ids[scoped_id] = entry["msg_id"]
            return

        if method in (
            "item/agentMessage/delta",
            "item/reasoning/summaryTextDelta",
            "item/reasoning/textDelta",
            "item/plan/delta",
        ):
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
                scoped_id, delta_kind, "", metadata=child_meta, status="streaming"
            )
            entry["content"] += delta
            self._session.emit_message_delta(entry["msg_id"], "content", delta, entry["content"])
            if not is_child_thread and method == "item/reasoning/summaryTextDelta":
                headline = _extract_reasoning_headline(entry["content"])
                if headline:
                    self._session.set_activity(headline)
            return

        if method in ("item/commandExecution/outputDelta", "item/fileChange/outputDelta"):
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
                scoped_id,
                "tool_use",
                "Run command" if is_cmd else "Edit files",
                metadata=meta,
                status="running",
            )
            raw_output = str(entry["metadata"].get("output") or "") + delta
            capped_output, truncated = _truncate_tool_output(raw_output)
            entry["metadata"]["output"] = capped_output
            if truncated:
                entry["metadata"]["output_truncated"] = True
            now = time.monotonic()
            last_flush = float(entry.get("last_output_flush") or 0.0)
            should_flush = (now - last_flush) >= 0.25
            if should_flush:
                entry["last_output_flush"] = now
            self._session.emit_message_delta(
                entry["msg_id"],
                "output",
                delta,
                capped_output,
                persist_now=should_flush,
                output_truncated=bool(entry["metadata"].get("output_truncated")),
            )
            return

        if method == "item/completed":
            item = params.get("item") if isinstance(params.get("item"), dict) else {}
            itype = str(item.get("type") or "")
            if itype == "userMessage":
                return
            if itype == "contextCompaction":
                if not is_child_thread:
                    self._session.append_message(
                        role="system",
                        kind="notice",
                        content="Context compacted",
                        metadata={"notice_kind": "compaction"},
                        status="done",
                    )
                return
            if itype == "subAgentActivity":
                if not is_child_thread:
                    self._handle_subagent_activity(item)
                return
            raw_item_id = str(item.get("id") or params.get("itemId") or _new_id())
            scoped_id = f"{notif_tid}:{raw_item_id}" if is_child_thread else raw_item_id
            with self._state_lock:
                has_existing = scoped_id in self._item_msgs
            kind, content, meta = self._summarize_codex_item(
                item, item_id=scoped_id, allow_empty_text=has_existing, is_completed=True
            )
            if kind == "skip":
                return
            if is_child_thread:
                meta["parent_tool_use_id"] = child_parent_call_id
                if itype == "agentMessage" and content.strip():
                    self._update_parent_subagent_card(
                        child_parent_call_id,
                        last_message=_compact_single_line(content, limit=120),
                    )
            failed = (
                item.get("status") == "failed"
                or bool(meta.get("is_error"))
                or (isinstance(item.get("exitCode"), int) and item.get("exitCode") != 0)
            )
            if not is_child_thread and meta.get("is_subagent"):
                if self._merge_collab_spawn_into_existing(scoped_id, meta, is_completed=True, failed=failed):
                    with self._state_lock:
                        self._item_msgs.pop(scoped_id, None)
                    return
                receivers = meta.get("receiver_thread_ids") or []
                if receivers:
                    with self._state_lock:
                        for tid in receivers:
                            self._subagent_thread_to_call_id.setdefault(tid, scoped_id)
            final_status = "error" if failed else "done"
            with self._state_lock:
                existing = self._item_msgs.pop(scoped_id, None)
            if existing is not None:
                merged_meta = {**existing["metadata"], **meta}
                prev_role = str(existing["metadata"].get("subagent_role") or "")
                if prev_role and prev_role not in ("Spawn", "Subagent") and merged_meta.get("subagent_role") in ("Spawn", "Subagent"):
                    merged_meta["subagent_role"] = prev_role
                if not failed and merged_meta.get("is_subagent") and not self._is_subagent_spawn_settled(merged_meta):
                    final_status = "running"
                self._session.update_message(
                    existing["msg_id"],
                    content=content or existing["content"],
                    metadata=merged_meta,
                    status=final_status,
                )
                if merged_meta.get("is_subagent"):
                    with self._state_lock:
                        self._subagent_call_msg_ids[scoped_id] = existing["msg_id"]
            else:
                if not failed and meta.get("is_subagent") and not self._is_subagent_spawn_settled(meta):
                    final_status = "running"
                msg = self._session.append_message(
                    role="assistant", kind=kind, content=content, metadata=meta, status=final_status
                )
                if meta.get("is_subagent"):
                    with self._state_lock:
                        self._subagent_call_msg_ids[scoped_id] = msg.id
            return

        if method == "turn/completed":
            with self._state_lock:
                parent_prefix = f"{self._thread_id}:" if self._thread_id else ""
                parent_keys = [
                    k
                    for k in self._item_msgs
                    if ":" not in k or (parent_prefix and k.startswith(parent_prefix))
                ]
                open_items = [self._item_msgs.pop(k) for k in parent_keys]
                self._turn_id = None
                self._active_user_msg_id = None
                started_at = self._turn_started_at
                self._turn_started_at = None
                last_usage = dict(self._last_token_usage)
                self._last_token_usage = {}
            for entry in open_items:
                self._session.update_message(
                    entry["msg_id"], content=entry["content"], metadata=entry["metadata"], status="done"
                )
            duration_ms = int(round((time.monotonic() - started_at) * 1000)) if started_at is not None else None
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else params
            t_status = str(turn.get("status") or "completed")
            is_interrupted = t_status == "interrupted"
            is_error = t_status in ("failed", "error")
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
            if is_interrupted:
                summary_content = "Turn interrupted"
            elif is_error:
                summary_content = "Turn failed"
            elif isinstance(duration_ms, int):
                summary_content = f"{duration_ms / 1000.0:.2f}s"
            else:
                summary_content = "Turn completed"
            summary_meta: Dict[str, Any] = {
                "status": t_status,
                "usage": usage,
                "thread_id": self._thread_id,
                "is_error": is_error,
                "is_interrupted": is_interrupted,
            }
            if duration_ms is not None:
                summary_meta["duration_ms"] = duration_ms
            self._session.append_message(
                role="system",
                kind="turn_summary",
                content=summary_content,
                metadata=summary_meta,
                status="error" if is_error else "done",
            )
            self._session.clear_pending_approvals()
            self._session.set_status(SessionStatus.IDLE)
            return

        if method == "error":
            err_msg = (
                params.get("message")
                or (params.get("error", {}).get("message") if isinstance(params.get("error"), dict) else None)
                or json.dumps(params, separators=(",", ":"))
            )
            if params.get("willRetry"):
                self._session.append_message(
                    role="system",
                    kind="notice",
                    content=f"Retrying: {err_msg}",
                    metadata={"notice_kind": "retry"},
                    status="done",
                )
            else:
                self._session.append_message(
                    role="assistant", kind="error", content=str(err_msg), status="error"
                )

    def _handle_server_request(self, rpc_id: Any, method: str, params: Dict[str, Any]) -> None:
        req_id = f"rpc-{rpc_id}"
        cwd = self._session.record.cwd
        if method == "item/tool/requestUserInput" or "requestUserInput" in method:
            questions = _normalize_questions(params.get("questions"))
            with self._state_lock:
                self._approval_rpc_ids[req_id] = {
                    "rpc_id": rpc_id,
                    "kind": "question",
                    "questions": questions,
                }
            summary = questions[0]["question"] if questions else "Waiting for your input"
            self._session.register_approval(
                PendingApproval(
                    request_id=req_id,
                    session_id=self._session.record.id,
                    tool_name="requestUserInput",
                    title="Question",
                    summary=summary,
                    input=params,
                    status="pending",
                    created_at=utc_now_iso(),
                    kind="question",
                    questions=questions,
                    allow_session_supported=False,
                )
            )
            return

        with self._state_lock:
            self._approval_rpc_ids[req_id] = {"rpc_id": rpc_id, "kind": "approval", "method": method}
        allow_session_supported = True
        if "commandExecution" in method:
            tool_name, title = "commandExecution", "Approve Command"
            summary = _summarize_tool_call("commandExecution", params, cwd=cwd)
        elif "fileChange" in method:
            tool_name, title = "fileChange", "Approve File Change"
            summary = _summarize_tool_call("fileChange", params, cwd=cwd)
        elif "permissions" in method:
            tool_name, title = "permissions", "Approve Permissions"
            summary = str(params.get("reason") or _summarize_tool_call("permissions", params, cwd=cwd))
            allow_session_supported = False
        else:
            tool_name, title = method, f"Approve {method}"
            summary = str(params.get("reason") or _summarize_tool_call(method, params, cwd=cwd))
            allow_session_supported = False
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
                kind="approval",
                allow_session_supported=allow_session_supported,
            )
        )

    def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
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
            for entry in open_items:
                try:
                    self._session.update_message(
                        entry["msg_id"],
                        content=entry["content"],
                        metadata=entry["metadata"],
                        status="done",
                    )
                except Exception:
                    pass
            self._finalize_running_subagent_cards()
            exit_code = (
                _kill_process_group(proc, timeout=0.5)
                if self._stop_event.is_set()
                else _wait_or_kill_process(proc, timeout=1.5)
            )
            if not self._stop_event.is_set() and self._handshake_done:
                if self._stderr_thread is not None:
                    self._stderr_thread.join(timeout=1.0)
                _close_proc_pipes(proc)
                with self._state_lock:
                    err_lines = list(self._stderr_tail[-5:])
                self._session.on_adapter_exit(self, exit_code, "\n".join(err_lines))


class CodexExecAdapter(_BaseChatAdapter):
    def __init__(self, session: ChatSession, env_overrides: Optional[Dict[str, str]] = None) -> None:
        self._session = session
        self._env_overrides = dict(env_overrides or {})
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._worker: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

    def is_alive(self) -> bool:
        return not self._stop_event.is_set()

    def start(self) -> None:
        self._stop_event.clear()
        if not resolve_binary("codex"):
            raise ValidationError("Executable not found on PATH: codex")

    def validate_steer(self) -> None:
        raise ValidationError("Mid-turn steer requires codex app-server")

    def steer(self, text: str, attachments: Optional[List[Attachment]] = None) -> None:
        raise ValidationError("Mid-turn steer requires codex app-server")

    def rewind(self, anchor: Optional[str] = None) -> bool:
        return False

    def _build_argv(self, attachments: Optional[List[Attachment]] = None) -> List[str]:
        codex_bin = resolve_binary("codex")
        if not codex_bin:
            raise ValidationError("Executable not found on PATH: codex")
        rec = self._session.record
        perm_flags: List[str] = []
        if rec.permission_mode == PermissionMode.FULL.value:
            perm_flags.append("--dangerously-bypass-approvals-and-sandbox")
        elif rec.permission_mode == PermissionMode.PLAN.value:
            perm_flags.extend(["--sandbox", "read-only"])
        if rec.reasoning_effort:
            perm_flags.extend(["-c", f'model_reasoning_effort="{rec.reasoning_effort}"'])
        image_flags: List[str] = []
        for att in attachments or []:
            image_flags.extend(["--image", att.disk_path])
        if rec.provider_session_id:
            argv = [codex_bin, "exec", "resume", "--json"]
            if rec.model:
                argv.extend(["--model", rec.model])
            return argv + perm_flags + image_flags + [rec.provider_session_id, "-"]
        argv = [codex_bin, "exec", "--json", "--cd", rec.cwd]
        if rec.model:
            argv.extend(["--model", rec.model])
        return argv + perm_flags + image_flags + ["-"]

    def send_user_message(
        self,
        text: str,
        user_msg_id: Optional[str] = None,
        attachments: Optional[List[Attachment]] = None,
    ) -> None:
        with self._lock:
            if (self._proc is not None and self._proc.poll() is None) or (
                self._worker is not None and self._worker.is_alive()
            ):
                raise ConflictError("Turn already running")
            argv = self._build_argv(attachments=attachments)
            worker = threading.Thread(
                target=self._run_turn,
                args=(argv, text),
                name=f"orca-codex-exec-{self._session.record.id}",
                daemon=True,
            )
            self._worker = worker
            worker.start()

    def _handle_exec_event(self, obj: Dict[str, Any], item_msgs: Dict[str, str]) -> bool:
        etype = str(obj.get("type") or "")
        if etype == "thread.started":
            tid = obj.get("thread_id") or obj.get("threadId")
            if isinstance(tid, str) and tid:
                self._session.update_provider_metadata(provider_session_id=tid)
            return False
        if etype in ("item.started", "item.updated", "item.completed"):
            item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
            item_id = str(item.get("id") or _new_id())
            raw_type = str(item.get("type") or "")
            if raw_type in ("user_message", "userMessage"):
                return False
            if raw_type in ("agent_message", "agentMessage"):
                kind, meta = "text", {}
                content = str(item.get("text") or _extract_text_blocks(item.get("content")))
            elif raw_type == "reasoning":
                kind, meta = "thinking", {}
                content = str(item.get("text") or _extract_text_blocks(item.get("summary")))
            else:
                kind = "tool_use"
                cwd = self._session.record.cwd
                content = _summarize_tool_call(raw_type or "tool", item, cwd=cwd)
                extra: Dict[str, Any] = {}
                if isinstance(item.get("aggregated_output"), str):
                    extra["output"] = item["aggregated_output"]
                elif isinstance(item.get("output"), str):
                    extra["output"] = item["output"]
                meta = _build_tool_metadata(raw_type or "tool", item, cwd, summary=content, extra=extra)
            status = "done" if etype == "item.completed" else ("running" if kind == "tool_use" else "streaming")
            existing_id = item_msgs.get(item_id)
            if existing_id:
                self._session.update_message(
                    existing_id, content=content, metadata=meta or None, status=status
                )
            elif kind in ("text", "thinking") and not content.strip():
                return False
            else:
                msg = self._session.append_message(
                    role="assistant", kind=kind, content=content, metadata=meta, status=status
                )
                item_msgs[item_id] = msg.id
            return False
        if etype == "turn.completed":
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
            self._session.append_message(
                role="system",
                kind="turn_summary",
                content="Turn completed",
                metadata={"usage": usage, "is_error": False},
                status="done",
            )
            return True
        if etype in ("turn.failed", "error"):
            err_val = obj.get("error") or obj.get("message") or "Codex turn failed"
            err_text = err_val.get("message") if isinstance(err_val, dict) else str(err_val)
            self._session.append_message(role="assistant", kind="error", content=str(err_text), status="error")
            return True
        return False

    def _run_turn(self, argv: List[str], text: str) -> None:
        try:
            proc = _spawn_pipe_process(argv, self._session.record.cwd, self._env_overrides)
        except OSError as exc:
            self._session.append_message(
                role="assistant", kind="error", content=f"Failed to launch codex exec: {exc}", status="error"
            )
            self._session.set_status(SessionStatus.IDLE)
            return

        with self._lock:
            self._proc = proc
        stderr_tail: List[str] = []
        stderr_lock = threading.Lock()
        stderr_thread = threading.Thread(
            target=_drain_stderr_stream,
            args=(proc.stderr, stderr_tail, stderr_lock, 20, 4000),
            name=f"orca-codex-exec-err-{self._session.record.id}",
            daemon=True,
        )
        stderr_thread.start()

        item_msgs: Dict[str, str] = {}
        turn_completed = False
        try:
            if proc.stdin is not None:
                proc.stdin.write(text or " ")
                proc.stdin.close()
            for obj in _iter_json_stream(proc.stdout, self._stop_event):
                if self._handle_exec_event(obj, item_msgs):
                    turn_completed = True
        except OSError:
            pass
        finally:
            code = (
                _kill_process_group(proc, timeout=0.5)
                if self._stop_event.is_set()
                else _wait_or_kill_process(proc, timeout=1.5)
            )
            stderr_thread.join(timeout=1.0)
            _close_proc_pipes(proc)
            with stderr_lock:
                stderr_text = "\n".join(stderr_tail[-5:])
            with self._lock:
                if self._proc is proc:
                    self._proc = None
            if not self._stop_event.is_set():
                if not turn_completed and code != 0:
                    self._session.append_message(
                        role="assistant",
                        kind="error",
                        content=stderr_text or f"codex exec exited with code {code}",
                        status="error",
                    )
                self._session.set_status(SessionStatus.IDLE)

    def interrupt(self) -> None:
        with self._lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            _kill_process_group(proc, timeout=0.5)

    def stop(self) -> Optional[int]:
        self._stop_event.set()
        with self._lock:
            proc = self._proc
            self._proc = None
        code = _kill_process_group(proc, timeout=1.0) if proc is not None else None
        if self._worker is not None and threading.current_thread() is not self._worker:
            self._worker.join(timeout=2.0)
        return code


def fork_codex_thread(
    cwd: str,
    source_thread_id: str,
    permission_mode: str = PermissionMode.DEFAULT.value,
    model: str = "",
    last_turn_id: Optional[str] = None,
    env_overrides: Optional[Dict[str, str]] = None,
) -> str:
    codex_bin = resolve_binary("codex")
    if not codex_bin:
        raise ValidationError("Executable not found on PATH: codex")
    if permission_mode == PermissionMode.FULL.value:
        approval_policy, sandbox = "never", "danger-full-access"
    elif permission_mode == PermissionMode.PLAN.value:
        approval_policy, sandbox = "on-request", "read-only"
    else:
        approval_policy, sandbox = "on-request", "workspace-write"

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
            codex_bin,
            "thread/fork",
            fork_params,
            cwd=cwd,
            env_overrides=env_overrides,
            timeout=8.0,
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
