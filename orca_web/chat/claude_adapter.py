from __future__ import annotations

import base64
import json
import os
import signal
import subprocess
import threading
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from ..models import (
    Attachment,
    PendingApproval,
    PermissionMode,
    SessionStatus,
    ValidationError,
    resolve_binary,
    utc_now_iso,
)
from .common import (
    _BaseChatAdapter,
    _build_tool_metadata,
    _close_proc_pipes,
    _drain_stderr_stream,
    _extract_subagent_tool_meta,
    _extract_text_blocks,
    _iter_json_stream,
    _kill_process_group,
    _new_id,
    _spawn_pipe_process,
    _stop_pipe_process,
    _summarize_tool_call,
    _wait_or_kill_process,
)

if TYPE_CHECKING:
    from .session import ChatSession


class ClaudeStreamAdapter(_BaseChatAdapter):
    def __init__(
        self,
        session: ChatSession,
        env_overrides: Optional[Dict[str, str]] = None,
    ) -> None:
        self._session = session
        self._env_overrides = dict(env_overrides or {})
        self._proc: Optional[subprocess.Popen[str]] = None
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._reader_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None
        self._stderr_tail: List[str] = []
        self._stream_blocks: Dict[Tuple[str, int], Dict[str, Any]] = {}
        self._turn_streamed: Dict[str, Dict[str, List[str]]] = {}
        self._tool_use_map: Dict[str, str] = {}
        self._approval_inputs: Dict[str, Dict[str, Any]] = {}

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None and not self._stop_event.is_set()

    def _build_argv(self, resume_at_uuid: Optional[str] = None) -> List[str]:
        claude_bin = resolve_binary("claude")
        if not claude_bin:
            raise ValidationError("Executable not found on PATH: claude")
        rec = self._session.record
        argv = [
            claude_bin,
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
        ]
        if rec.permission_mode == PermissionMode.FULL.value:
            argv.append("--dangerously-skip-permissions")
        else:
            argv.extend(["--permission-prompt-tool", "stdio"])
            if rec.permission_mode in (
                PermissionMode.DEFAULT.value,
                PermissionMode.ACCEPT_EDITS.value,
                PermissionMode.PLAN.value,
            ):
                argv.extend(["--permission-mode", rec.permission_mode])
        if rec.model:
            argv.extend(["--model", rec.model])
        if rec.reasoning_effort:
            argv.extend(["--effort", rec.reasoning_effort])
        if rec.pending_fork_session_id:
            argv.extend(["--resume", rec.pending_fork_session_id, "--fork-session"])
            effective_resume_at = resume_at_uuid or rec.pending_fork_resume_at
            if effective_resume_at:
                argv.extend(["--resume-session-at", effective_resume_at])
        elif rec.provider_session_id:
            argv.extend(["--resume", rec.provider_session_id])
            if resume_at_uuid:
                argv.extend(["--resume-session-at", resume_at_uuid])
        return argv

    def start(self) -> None:
        if self.is_alive():
            return
        self._stop_event.clear()
        resume_at_uuid = self._session.consume_resume_at_uuid()
        argv = self._build_argv(resume_at_uuid=resume_at_uuid)
        try:
            self._proc = _spawn_pipe_process(argv, self._session.record.cwd, self._env_overrides)
        except OSError as exc:
            if resume_at_uuid:
                self._session.set_resume_at_uuid(resume_at_uuid)
            raise ValidationError(f"Failed to launch claude: {exc}") from exc

        self._reader_thread = threading.Thread(
            target=self._read_stdout,
            name=f"orca-claude-out-{self._session.record.id}",
            daemon=True,
        )
        self._stderr_thread = threading.Thread(
            target=self._read_stderr,
            name=f"orca-claude-err-{self._session.record.id}",
            daemon=True,
        )
        self._reader_thread.start()
        self._stderr_thread.start()

    def _write_line(self, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload, separators=(",", ":")) + "\n"
        with self._write_lock:
            proc = self._proc
            if proc is None or proc.stdin is None or proc.poll() is not None:
                raise ValidationError("Claude process is not running")
            try:
                proc.stdin.write(raw)
                proc.stdin.flush()
            except OSError as exc:
                raise ValidationError(f"Failed writing to claude stdin: {exc}") from exc

    def _build_user_content(
        self,
        text: str,
        attachments: Optional[List[Attachment]] = None,
    ) -> Any:
        if not attachments:
            return text
        blocks: List[Dict[str, Any]] = []
        for att in attachments:
            try:
                with open(att.disk_path, "rb") as fh:
                    raw = fh.read()
            except OSError as exc:
                raise ValidationError(f"Attachment file unreadable: {att.id}") from exc
            blocks.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": att.media_type,
                        "data": base64.b64encode(raw).decode("ascii"),
                    },
                }
            )
        if text:
            blocks.append({"type": "text", "text": text})
        return blocks

    def send_user_message(
        self,
        text: str,
        user_msg_id: Optional[str] = None,
        attachments: Optional[List[Attachment]] = None,
    ) -> None:
        content = self._build_user_content(text, attachments)
        if not self.is_alive():
            self.start()
        self._write_line({"type": "user", "message": {"role": "user", "content": content}})

    def validate_steer(self) -> None:
        if not self.is_alive():
            raise ValidationError("Claude process is not running")

    def steer(self, text: str, attachments: Optional[List[Attachment]] = None) -> None:
        self.validate_steer()
        content = self._build_user_content(text, attachments)
        self._write_line({"type": "user", "message": {"role": "user", "content": content}})

    def rewind(self, anchor: Optional[str] = None) -> bool:
        self.stop()
        with self._state_lock:
            self._stream_blocks.clear()
            self._turn_streamed.clear()
            self._tool_use_map.clear()
            self._approval_inputs.clear()
        self._session.set_resume_at_uuid(anchor)
        return True

    def resolve_approval(self, request_id: str, decision: str, message: str = "") -> None:
        with self._state_lock:
            orig_input = self._approval_inputs.pop(request_id, {})
        if decision in ("allow", "allow_session"):
            resp_payload: Dict[str, Any] = {"behavior": "allow", "updatedInput": orig_input}
        else:
            resp_payload = {"behavior": "deny", "message": message or "Denied by user"}
        self._write_line(
            {
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": request_id,
                    "response": resp_payload,
                },
            }
        )

    def interrupt(self) -> None:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        try:
            self._write_line(
                {
                    "type": "control_request",
                    "request_id": _new_id(),
                    "request": {"subtype": "interrupt"},
                }
            )
            return
        except ValidationError:
            pass
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGINT)
        except OSError:
            pass

    def stop(self) -> Optional[int]:
        self._stop_event.set()
        proc = self._proc
        if proc is None:
            return None
        code = _stop_pipe_process(proc, self._write_lock, self._reader_thread, self._stderr_thread)
        self._proc = None
        return code

    def _read_stderr(self) -> None:
        proc = self._proc
        if proc is not None:
            _drain_stderr_stream(proc.stderr, self._stderr_tail, self._state_lock)

    def _extract_parent_tool_use_id(self, obj: Dict[str, Any]) -> str:
        raw = obj.get("parent_tool_use_id") or obj.get("parentToolUseID")
        return raw.strip() if isinstance(raw, str) and raw.strip() else ""

    def _finalize_open_streams(self, parent_id: Optional[str] = None) -> None:
        with self._state_lock:
            if parent_id is None:
                open_blocks = list(self._stream_blocks.values())
                self._stream_blocks.clear()
            else:
                keys = [k for k in self._stream_blocks if k[0] == parent_id]
                open_blocks = [self._stream_blocks.pop(k) for k in keys]
        for blk in open_blocks:
            self._session.update_message(blk["msg_id"], content=blk["content"], status="done")

    def _handle_stream_event(self, obj: Dict[str, Any]) -> None:
        inner = obj.get("event")
        if not isinstance(inner, dict):
            return
        parent_id = self._extract_parent_tool_use_id(obj)
        etype = inner.get("type")
        idx = int(inner.get("index", 0)) if isinstance(inner.get("index"), int) else 0
        block_key = (parent_id, idx)
        child_meta: Optional[Dict[str, Any]] = {"parent_tool_use_id": parent_id} if parent_id else None

        if etype == "content_block_start":
            cb = inner.get("content_block")
            if not isinstance(cb, dict):
                return
            cb_type = cb.get("type")
            if cb_type in ("text", "thinking"):
                with self._state_lock:
                    prev_blk = self._stream_blocks.pop(block_key, None)
                if prev_blk is not None:
                    self._session.update_message(prev_blk["msg_id"], content=prev_blk["content"], status="done")
                initial = str(cb.get("text" if cb_type == "text" else "thinking") or "")
                msg = self._session.append_message(
                    role="assistant",
                    kind=cb_type,
                    content=initial,
                    metadata=child_meta,
                    status="streaming",
                )
                with self._state_lock:
                    self._stream_blocks[block_key] = {"msg_id": msg.id, "kind": cb_type, "content": initial}
                    bucket = self._turn_streamed.setdefault(parent_id, {"text": [], "thinking": []})
                    bucket[cb_type].append(msg.id)
        elif etype == "content_block_delta":
            delta = inner.get("delta")
            if not isinstance(delta, dict):
                return
            dtype = delta.get("type")
            if dtype == "text_delta":
                kind, chunk = "text", str(delta.get("text") or "")
            elif dtype == "thinking_delta":
                kind, chunk = "thinking", str(delta.get("thinking") or "")
            else:
                return
            if not chunk:
                return
            with self._state_lock:
                blk = self._stream_blocks.get(block_key)
            if blk is None:
                msg = self._session.append_message(
                    role="assistant",
                    kind=kind,
                    content="",
                    metadata=child_meta,
                    status="streaming",
                )
                blk = {"msg_id": msg.id, "kind": kind, "content": ""}
                with self._state_lock:
                    self._stream_blocks[block_key] = blk
                    bucket = self._turn_streamed.setdefault(parent_id, {"text": [], "thinking": []})
                    bucket[kind].append(msg.id)
            blk["content"] += chunk
            self._session.emit_message_delta(blk["msg_id"], "content", chunk, blk["content"])
        elif etype == "content_block_stop":
            with self._state_lock:
                blk = self._stream_blocks.pop(block_key, None)
            if blk is not None:
                self._session.update_message(blk["msg_id"], content=blk["content"], status="done")

    def _merge_assistant_meta(
        self,
        msg_id: str,
        uuid_str: str,
        parent_id: str,
    ) -> Optional[Dict[str, Any]]:
        if not uuid_str and not parent_id:
            return None
        existing = self._session.store.get_chat_message(msg_id)
        meta = dict(existing.metadata) if existing is not None else {}
        if parent_id:
            meta["parent_tool_use_id"] = parent_id
        elif uuid_str:
            meta["provider_uuid"] = uuid_str
        return meta

    def _handle_assistant(self, obj: Dict[str, Any]) -> None:
        message = obj.get("message")
        if not isinstance(message, dict):
            return
        blocks = message.get("content")
        if not isinstance(blocks, list):
            return

        parent_id = self._extract_parent_tool_use_id(obj)
        is_sidechain = bool(obj.get("isSidechain") or parent_id)
        raw_uuid = obj.get("uuid") or message.get("uuid")
        uuid_str = "" if is_sidechain else (raw_uuid.strip() if isinstance(raw_uuid, str) and raw_uuid.strip() else "")
        base_meta: Optional[Dict[str, Any]] = None
        if parent_id:
            base_meta = {"parent_tool_use_id": parent_id}
        elif uuid_str:
            base_meta = {"provider_uuid": uuid_str}

        self._finalize_open_streams(parent_id=parent_id)
        with self._state_lock:
            bucket = self._turn_streamed.pop(parent_id, {"text": [], "thinking": []})
            streamed_text = list(bucket.get("text") or [])
            streamed_thinking = list(bucket.get("thinking") or [])

        text_idx = 0
        thinking_idx = 0
        for block in blocks:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "thinking":
                text_val = str(block.get("thinking") or "")
                if thinking_idx < len(streamed_thinking):
                    msg_id = streamed_thinking[thinking_idx]
                    thinking_idx += 1
                    self._session.update_message(
                        msg_id,
                        content=text_val,
                        metadata=self._merge_assistant_meta(msg_id, uuid_str, parent_id),
                        status="done",
                    )
                elif text_val:
                    self._session.append_message(
                        role="assistant", kind="thinking", content=text_val, metadata=base_meta, status="done"
                    )
            elif btype == "text":
                text_val = str(block.get("text") or "")
                if text_idx < len(streamed_text):
                    msg_id = streamed_text[text_idx]
                    text_idx += 1
                    self._session.update_message(
                        msg_id,
                        content=text_val,
                        metadata=self._merge_assistant_meta(msg_id, uuid_str, parent_id),
                        status="done",
                    )
                elif text_val:
                    self._session.append_message(
                        role="assistant", kind="text", content=text_val, metadata=base_meta, status="done"
                    )
            elif btype == "tool_use":
                tool_id = str(block.get("id") or _new_id())
                tool_name = str(block.get("name") or "tool")
                tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                cwd = self._session.record.cwd
                summary = _summarize_tool_call(tool_name, tool_input, cwd=cwd)
                extra: Dict[str, Any] = {"tool_use_id": tool_id}
                if parent_id:
                    extra["parent_tool_use_id"] = parent_id
                elif uuid_str:
                    extra["provider_uuid"] = uuid_str
                sub_meta = _extract_subagent_tool_meta(tool_name, tool_input)
                if sub_meta:
                    extra.update(sub_meta)
                meta = _build_tool_metadata(tool_name, tool_input, cwd, summary=summary, extra=extra)
                with self._state_lock:
                    existing_msg_id = self._tool_use_map.get(tool_id)
                if existing_msg_id:
                    self._session.update_message(
                        existing_msg_id, content=summary, metadata=meta, status="running"
                    )
                else:
                    msg = self._session.append_message(
                        role="assistant", kind="tool_use", content=summary, metadata=meta, status="running"
                    )
                    with self._state_lock:
                        self._tool_use_map[tool_id] = msg.id

    def _handle_user(self, obj: Dict[str, Any]) -> None:
        message = obj.get("message")
        if not isinstance(message, dict):
            return
        blocks = message.get("content")
        if not isinstance(blocks, list):
            return
        parent_id = self._extract_parent_tool_use_id(obj)
        for block in blocks:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            tool_use_id = str(block.get("tool_use_id") or "")
            is_error = bool(block.get("is_error", False))
            output_text = _extract_text_blocks(block.get("content"))
            with self._state_lock:
                target_msg_id = self._tool_use_map.get(tool_use_id)
            if target_msg_id:
                existing = self._session.store.get_chat_message(target_msg_id)
                meta = dict(existing.metadata) if existing is not None else {"tool_use_id": tool_use_id}
                meta["output"] = output_text
                meta["is_error"] = is_error
                self._session.update_message(
                    target_msg_id, metadata=meta, status="error" if is_error else "done"
                )
            else:
                res_meta: Dict[str, Any] = {"tool_use_id": tool_use_id, "is_error": is_error}
                if parent_id:
                    res_meta["parent_tool_use_id"] = parent_id
                self._session.append_message(
                    role="tool",
                    kind="tool_result",
                    content=output_text,
                    metadata=res_meta,
                    status="error" if is_error else "done",
                )

    def _handle_control_request(self, obj: Dict[str, Any]) -> None:
        request_id = str(obj.get("request_id") or _new_id())
        req = obj.get("request")
        if not isinstance(req, dict) or str(req.get("subtype") or "") != "can_use_tool":
            return
        parent_id = self._extract_parent_tool_use_id(obj) or self._extract_parent_tool_use_id(req)
        tool_name = str(req.get("tool_name") or req.get("toolName") or "tool")
        tool_input = req.get("input") if isinstance(req.get("input"), dict) else {}
        with self._state_lock:
            self._approval_inputs[request_id] = tool_input
        title = f"Approve {tool_name} (Subagent)" if parent_id else f"Approve {tool_name}"
        approval = PendingApproval(
            request_id=request_id,
            session_id=self._session.record.id,
            tool_name=tool_name,
            title=title,
            summary=_summarize_tool_call(tool_name, tool_input, cwd=self._session.record.cwd),
            input=tool_input,
            status="pending",
            created_at=utc_now_iso(),
        )
        self._session.register_approval(approval)

    def _handle_result(self, obj: Dict[str, Any]) -> None:
        self._finalize_open_streams()
        with self._state_lock:
            self._turn_streamed.clear()
        sid = obj.get("session_id")
        if isinstance(sid, str) and sid:
            self._session.update_provider_metadata(provider_session_id=sid)
        is_error = bool(obj.get("is_error", False))
        result_text = obj.get("result")
        if is_error and isinstance(result_text, str) and result_text.strip():
            err_clean = result_text.strip()
            last_msg = self._session.store.get_last_chat_message(self._session.record.id)
            if last_msg is None or last_msg.content.strip() != err_clean:
                self._session.append_message(
                    role="assistant", kind="error", content=err_clean, status="error"
                )
        duration_ms = obj.get("duration_ms")
        cost_usd = obj.get("total_cost_usd")
        if cost_usd is None:
            cost_usd = obj.get("cost_usd")
        usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
        parts: List[str] = []
        if isinstance(duration_ms, (int, float)):
            parts.append(f"{duration_ms / 1000.0:.2f}s")
        if isinstance(cost_usd, (int, float)):
            parts.append(f"${cost_usd:.4f}")
        summary_text = " · ".join(parts) if parts else ("Turn failed" if is_error else "Turn completed")
        self._session.append_message(
            role="system",
            kind="turn_summary",
            content=summary_text,
            metadata={
                "duration_ms": duration_ms,
                "cost_usd": cost_usd,
                "usage": usage,
                "session_id": sid or self._session.record.provider_session_id,
                "subtype": obj.get("subtype", ""),
                "is_error": is_error,
            },
            status="error" if is_error else "done",
        )
        self._session.clear_pending_approvals()
        self._session.set_status(SessionStatus.IDLE)

    def _handle_event(self, obj: Dict[str, Any]) -> None:
        etype = obj.get("type")
        if etype == "system":
            if obj.get("subtype") == "init":
                sid = obj.get("session_id")
                model = obj.get("model")
                self._session.update_provider_metadata(
                    provider_session_id=sid if isinstance(sid, str) else None,
                    resolved_model=model if isinstance(model, str) else None,
                )
        elif etype == "stream_event":
            self._handle_stream_event(obj)
        elif etype == "assistant":
            self._handle_assistant(obj)
        elif etype == "user":
            self._handle_user(obj)
        elif etype == "control_request":
            self._handle_control_request(obj)
        elif etype == "result":
            self._handle_result(obj)

    def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for obj in _iter_json_stream(proc.stdout, self._stop_event):
                self._handle_event(obj)
        finally:
            self._finalize_open_streams()
            exit_code = (
                _kill_process_group(proc, timeout=0.5)
                if self._stop_event.is_set()
                else _wait_or_kill_process(proc, timeout=1.5)
            )
            if not self._stop_event.is_set():
                if self._stderr_thread is not None:
                    self._stderr_thread.join(timeout=1.0)
                _close_proc_pipes(proc)
                with self._state_lock:
                    err_lines = list(self._stderr_tail[-5:])
                self._session.on_adapter_exit(self, exit_code, "\n".join(err_lines))
