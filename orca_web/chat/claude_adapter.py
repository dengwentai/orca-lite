from __future__ import annotations

import base64
import json
import os
import re
import signal
import subprocess
import threading
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple

from ..models import (
    Attachment,
    NotFoundError,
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
    _compact_single_line,
    _drain_stderr_stream,
    _extract_reasoning_headline,
    _extract_subagent_tool_meta,
    _extract_text_blocks,
    _iter_json_stream,
    _kill_process_group,
    _new_id,
    _normalize_questions,
    _normalize_todos,
    _spawn_pipe_process,
    _stop_pipe_process,
    _summarize_tool_call,
    _truncate_tool_output,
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
        self._last_primary_usage: Dict[str, Any] = {}
        self._last_primary_model: str = ""
        self._context_window: int = 0
        self._task_to_tool_use_id: Dict[str, str] = {}
        self._background_tool_use_ids: Set[str] = set()
        self._settled_background_tool_use_ids: Set[str] = set()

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
        with self._state_lock:
            self._last_primary_usage.clear()
            self._last_primary_model = ""
            self._context_window = 0
            self._task_to_tool_use_id.clear()
            self._background_tool_use_ids.clear()
            self._settled_background_tool_use_ids.clear()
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
            self._last_primary_usage.clear()
            self._last_primary_model = ""
            self._context_window = 0
            self._task_to_tool_use_id.clear()
            self._background_tool_use_ids.clear()
            self._settled_background_tool_use_ids.clear()
        self._session.set_resume_at_uuid(anchor)
        return True

    def resolve_approval(
        self,
        request_id: str,
        decision: str,
        message: str = "",
        answers: Optional[Dict[str, Any]] = None,
    ) -> None:
        with self._state_lock:
            entry = self._approval_inputs.get(request_id)
        if entry is None:
            raise NotFoundError(f"Approval request not found: {request_id}")
        orig_input = entry.get("input") if isinstance(entry.get("input"), dict) else {}
        suggestions = entry.get("suggestions") if isinstance(entry.get("suggestions"), list) else []
        kind = str(entry.get("kind") or "approval")
        questions = entry.get("questions") if isinstance(entry.get("questions"), list) else []

        if decision in ("allow", "allow_session"):
            if kind == "question":
                raw_answers = answers if isinstance(answers, dict) else {}
                normalized_answers: Dict[str, str] = {}
                for q in questions:
                    if not isinstance(q, dict):
                        continue
                    qid = str(q.get("id") or "")
                    qtext = str(q.get("question") or qid)
                    val: Any = None
                    if qid and qid in raw_answers:
                        val = raw_answers[qid]
                    elif qtext and qtext in raw_answers:
                        val = raw_answers[qtext]
                    if val is not None:
                        if isinstance(val, list):
                            normalized_answers[qtext] = ", ".join(
                                str(x).strip() for x in val if x is not None and str(x).strip()
                            )
                        else:
                            normalized_answers[qtext] = str(val)
                known_keys = {
                    str(q.get("id") or "") for q in questions if isinstance(q, dict)
                } | {
                    str(q.get("question") or "") for q in questions if isinstance(q, dict)
                }
                for key, val in raw_answers.items():
                    if val is None:
                        continue
                    key_str = str(key)
                    if key_str not in normalized_answers and key_str not in known_keys:
                        if isinstance(val, list):
                            normalized_answers[key_str] = ", ".join(
                                str(x).strip() for x in val if x is not None and str(x).strip()
                            )
                        else:
                            normalized_answers[key_str] = str(val)
                resp_payload: Dict[str, Any] = {
                    "behavior": "allow",
                    "updatedInput": {**orig_input, "answers": normalized_answers},
                }
            else:
                resp_payload = {"behavior": "allow", "updatedInput": orig_input}
                if decision == "allow_session" and suggestions:
                    updated_perms: List[Dict[str, Any]] = []
                    for item in suggestions:
                        if not isinstance(item, dict):
                            continue
                        copied = dict(item)
                        copied["destination"] = "session"
                        updated_perms.append(copied)
                    if updated_perms:
                        resp_payload["updatedPermissions"] = updated_perms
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
        with self._state_lock:
            self._approval_inputs.pop(request_id, None)
        if (
            kind == "plan"
            and decision in ("allow", "allow_session")
            and self._session.record.permission_mode == PermissionMode.PLAN.value
        ):
            try:
                self._write_line(
                    {
                        "type": "control_request",
                        "request_id": _new_id(),
                        "request": {
                            "subtype": "set_permission_mode",
                            "mode": PermissionMode.DEFAULT.value,
                        },
                    }
                )
            except ValidationError:
                pass
            self._session.update_record_fields(permission_mode=PermissionMode.DEFAULT.value)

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

    def _activity_for_claude_tool(self, tool_name: str) -> str:
        if tool_name == "Bash":
            return "Running a command"
        if tool_name in ("Edit", "Write", "MultiEdit"):
            return "Editing files"
        if tool_name in ("Read", "Glob", "Grep"):
            return "Reading codebase"
        if tool_name in ("WebSearch", "WebFetch"):
            return "Searching the web"
        if tool_name in ("Agent", "Task"):
            return "Running subagent"
        return f"Running {tool_name}"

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
                if cb_type == "thinking" and not parent_id:
                    headline = _extract_reasoning_headline(initial)
                    self._session.set_activity(headline or "Thinking...")
                if initial.strip():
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
            elif cb_type == "tool_use":
                tool_id = str(cb.get("id") or _new_id())
                tool_name = str(cb.get("name") or "tool")
                tool_input = cb.get("input") if isinstance(cb.get("input"), dict) else {}
                if not parent_id:
                    self._session.set_activity(self._activity_for_claude_tool(tool_name))
                cwd = self._session.record.cwd
                summary = _summarize_tool_call(tool_name, tool_input, cwd=cwd)
                extra: Dict[str, Any] = {"tool_use_id": tool_id}
                if parent_id:
                    extra["parent_tool_use_id"] = parent_id
                sub_meta = _extract_subagent_tool_meta(tool_name, tool_input)
                if sub_meta:
                    extra.update(sub_meta)
                    if tool_input.get("run_in_background") is True:
                        extra["subagent_background"] = True
                        with self._state_lock:
                            self._background_tool_use_ids.add(tool_id)
                meta = _build_tool_metadata(tool_name, tool_input, cwd, summary=summary, extra=extra)
                with self._state_lock:
                    existing_msg_id = self._tool_use_map.get(tool_id)
                if not existing_msg_id:
                    msg = self._session.append_message(
                        role="assistant", kind="tool_use", content=summary, metadata=meta, status="running"
                    )
                    with self._state_lock:
                        self._tool_use_map[tool_id] = msg.id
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
                if not chunk.strip():
                    return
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
            if dtype == "thinking_delta" and not parent_id:
                headline = _extract_reasoning_headline(blk["content"])
                self._session.set_activity(headline or "Thinking...")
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
        if not is_sidechain:
            raw_msg_model = message.get("model")
            if isinstance(raw_msg_model, str) and raw_msg_model.strip():
                with self._state_lock:
                    self._last_primary_model = raw_msg_model.strip()
        raw_usage = message.get("usage")
        if not is_sidechain and isinstance(raw_usage, dict):
            msg_usage = dict(raw_usage)
            used = (
                int(msg_usage.get("input_tokens") or 0)
                + int(msg_usage.get("cache_creation_input_tokens") or 0)
                + int(msg_usage.get("cache_read_input_tokens") or 0)
                + int(msg_usage.get("output_tokens") or 0)
            )
            with self._state_lock:
                self._last_primary_usage = msg_usage
                cw = self._context_window
            if cw > 0 and used > 0:
                self._session.set_context_usage(
                    {
                        "used_tokens": used,
                        "context_window": cw,
                        "percent": min(100.0, round(used / cw * 100.0, 1)),
                    }
                )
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
                if not text_val.strip():
                    continue
                if thinking_idx < len(streamed_thinking):
                    msg_id = streamed_thinking[thinking_idx]
                    thinking_idx += 1
                    self._session.update_message(
                        msg_id,
                        content=text_val,
                        metadata=self._merge_assistant_meta(msg_id, uuid_str, parent_id),
                        status="done",
                    )
                else:
                    self._session.append_message(
                        role="assistant", kind="thinking", content=text_val, metadata=base_meta, status="done"
                    )
            elif btype == "text":
                text_val = str(block.get("text") or "")
                if not text_val.strip():
                    continue
                if text_idx < len(streamed_text):
                    msg_id = streamed_text[text_idx]
                    text_idx += 1
                    self._session.update_message(
                        msg_id,
                        content=text_val,
                        metadata=self._merge_assistant_meta(msg_id, uuid_str, parent_id),
                        status="done",
                    )
                else:
                    self._session.append_message(
                        role="assistant", kind="text", content=text_val, metadata=base_meta, status="done"
                    )
            elif btype == "tool_use":
                tool_id = str(block.get("id") or _new_id())
                tool_name = str(block.get("name") or "tool")
                tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                if tool_name == "TodoWrite" and not parent_id and isinstance(tool_input.get("todos"), list):
                    self._session.set_todos(_normalize_todos(tool_input["todos"]))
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
                    if tool_input.get("run_in_background") is True:
                        extra["subagent_background"] = True
                        with self._state_lock:
                            self._background_tool_use_ids.add(tool_id)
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
            output_text, truncated = _truncate_tool_output(_extract_text_blocks(block.get("content")))
            with self._state_lock:
                target_msg_id = self._tool_use_map.get(tool_use_id)
                is_bg = tool_use_id in self._background_tool_use_ids
                is_settled_bg = tool_use_id in self._settled_background_tool_use_ids
            if target_msg_id:
                existing = self._session.store.get_chat_message(target_msg_id)
                meta = dict(existing.metadata) if existing is not None else {"tool_use_id": tool_use_id}
                if is_settled_bg or (
                    existing is not None
                    and bool(meta.get("subagent_background"))
                    and existing.status in ("done", "error")
                ):
                    meta["subagent_launch_note"] = output_text
                    self._session.update_message(target_msg_id, metadata=meta)
                elif is_bg and not is_error:
                    meta["subagent_launch_note"] = output_text
                    self._session.update_message(target_msg_id, metadata=meta, status="running")
                else:
                    if is_bg:
                        with self._state_lock:
                            self._background_tool_use_ids.discard(tool_use_id)
                    meta["output"] = output_text
                    meta["is_error"] = is_error
                    if truncated:
                        meta["output_truncated"] = True
                    self._session.update_message(
                        target_msg_id, metadata=meta, status="error" if is_error else "done"
                    )
            else:
                res_meta: Dict[str, Any] = {"tool_use_id": tool_use_id, "is_error": is_error}
                if truncated:
                    res_meta["output_truncated"] = True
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
        raw_suggestions = req.get("permission_suggestions")
        if raw_suggestions is None:
            raw_suggestions = req.get("permissionSuggestions")
        suggestions = (
            [dict(s) for s in raw_suggestions if isinstance(s, dict)]
            if isinstance(raw_suggestions, list)
            else []
        )

        kind = "approval"
        questions: List[Dict[str, Any]] = []
        plan_text = ""
        allow_session_supported = len(suggestions) > 0

        if tool_name == "AskUserQuestion":
            kind = "question"
            questions = _normalize_questions(tool_input.get("questions"))
            allow_session_supported = False
            title = "Question (Subagent)" if parent_id else "Question"
            summary = questions[0]["question"] if questions else "Waiting for your answer"
        elif tool_name == "ExitPlanMode":
            kind = "plan"
            plan_text = str(tool_input.get("plan") or "")
            allow_session_supported = False
            title = "Review Plan (Subagent)" if parent_id else "Review Plan"
            summary = (
                _compact_single_line(plan_text, limit=100)
                if plan_text.strip()
                else "Approve implementation plan"
            )
        else:
            title = f"Approve {tool_name} (Subagent)" if parent_id else f"Approve {tool_name}"
            summary = _summarize_tool_call(tool_name, tool_input, cwd=self._session.record.cwd)

        with self._state_lock:
            self._approval_inputs[request_id] = {
                "tool_name": tool_name,
                "input": tool_input,
                "suggestions": suggestions,
                "kind": kind,
                "questions": questions,
            }
        approval = PendingApproval(
            request_id=request_id,
            session_id=self._session.record.id,
            tool_name=tool_name,
            title=title,
            summary=summary,
            input=tool_input,
            status="pending",
            created_at=utc_now_iso(),
            kind=kind,
            questions=questions,
            plan_text=plan_text,
            allow_session_supported=allow_session_supported,
        )
        self._session.register_approval(approval)

    @staticmethod
    def _extract_context_window(model_usage: Dict[str, Any], candidates: Tuple[str, ...]) -> int:
        def _cw_of(info: Any) -> int:
            if not isinstance(info, dict):
                return 0
            cw = info.get("contextWindow") or info.get("context_window") or 0
            return int(cw) if isinstance(cw, (int, float)) and cw > 0 else 0

        def _strip_suffix(name: str) -> str:
            return re.sub(r"\[[^\]]*\]$", "", name).strip().lower()

        for key in candidates:
            if not key:
                continue
            cw = _cw_of(model_usage.get(key))
            if cw > 0:
                return cw

        normalized_entries = [(_strip_suffix(str(k)), _cw_of(v)) for k, v in model_usage.items()]
        for key in candidates:
            norm = _strip_suffix(key)
            if not norm:
                continue
            for entry_key, cw in normalized_entries:
                if cw > 0 and entry_key == norm:
                    return cw
            for entry_key, cw in normalized_entries:
                if cw > 0 and (entry_key.startswith(f"claude-{norm}") or f"-{norm}-" in entry_key or entry_key.endswith(f"-{norm}")):
                    return cw

        for _, cw in normalized_entries:
            if cw > 0:
                return cw
        return 0

    def _update_context_usage_from_result(self, obj: Dict[str, Any], usage: Dict[str, Any]) -> None:
        model_usage = obj.get("modelUsage") if isinstance(obj.get("modelUsage"), dict) else {}
        rec = self._session.record
        with self._state_lock:
            last_model = self._last_primary_model
        ctx_window = self._extract_context_window(model_usage, (last_model, rec.resolved_model, rec.model))
        if ctx_window <= 0:
            raw_cw = usage.get("context_window") or usage.get("contextWindow") or obj.get("context_window")
            if isinstance(raw_cw, (int, float)) and raw_cw > 0:
                ctx_window = int(raw_cw)
        with self._state_lock:
            if ctx_window > 0:
                self._context_window = ctx_window
            else:
                ctx_window = self._context_window
            primary_usage = dict(self._last_primary_usage)
            self._last_primary_usage = {}
        if ctx_window > 0:
            source_usage = primary_usage if primary_usage else usage
            ctx_used = (
                int(source_usage.get("input_tokens") or 0)
                + int(source_usage.get("cache_creation_input_tokens") or 0)
                + int(source_usage.get("cache_read_input_tokens") or 0)
                + int(source_usage.get("output_tokens") or 0)
            )
            pct = min(100.0, round((ctx_used / ctx_window) * 100.0, 1))
            self._session.set_context_usage(
                {
                    "used_tokens": ctx_used,
                    "context_window": ctx_window,
                    "percent": pct,
                }
            )

    def _handle_result(self, obj: Dict[str, Any]) -> None:
        self._finalize_open_streams()
        with self._state_lock:
            self._turn_streamed.clear()
        sid = obj.get("session_id")
        if isinstance(sid, str) and sid:
            self._session.update_provider_metadata(provider_session_id=sid)
        subtype = str(obj.get("subtype") or "")
        is_interrupted = "interrupt" in subtype.lower()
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
        self._update_context_usage_from_result(obj, usage)
        parts: List[str] = []
        if isinstance(duration_ms, (int, float)):
            parts.append(f"{duration_ms / 1000.0:.2f}s")
        if isinstance(cost_usd, (int, float)):
            parts.append(f"${cost_usd:.4f}")
        if is_interrupted:
            summary_text = "Turn interrupted"
        elif parts:
            summary_text = " · ".join(parts)
        else:
            summary_text = "Turn failed" if is_error else "Turn completed"
        summary_meta: Dict[str, Any] = {
            "duration_ms": duration_ms,
            "cost_usd": cost_usd,
            "usage": usage,
            "session_id": sid or self._session.record.provider_session_id,
            "subtype": subtype,
            "is_error": is_error,
            "is_interrupted": is_interrupted,
        }
        num_turns = obj.get("num_turns")
        if isinstance(num_turns, int):
            summary_meta["num_turns"] = num_turns
        cache_read = usage.get("cache_read_input_tokens")
        if isinstance(cache_read, int):
            summary_meta["cache_read_input_tokens"] = cache_read
        cache_creation = usage.get("cache_creation_input_tokens")
        if isinstance(cache_creation, int):
            summary_meta["cache_creation_input_tokens"] = cache_creation
        self._session.append_message(
            role="system",
            kind="turn_summary",
            content=summary_text,
            metadata=summary_meta,
            status="error" if is_error else "done",
        )
        self._session.clear_pending_approvals()
        self._session.set_status(SessionStatus.IDLE)

    def _handle_system(self, obj: Dict[str, Any]) -> None:
        subtype = obj.get("subtype")
        if subtype == "init":
            sid = obj.get("session_id")
            model = obj.get("model")
            self._session.update_provider_metadata(
                provider_session_id=sid if isinstance(sid, str) else None,
                resolved_model=model if isinstance(model, str) else None,
            )
        elif subtype == "compact_boundary":
            self._session.append_message(
                role="system",
                kind="notice",
                content="Context compacted",
                metadata={"notice_kind": "compaction"},
                status="done",
            )
        elif subtype == "api_retry":
            err_detail = str(obj.get("error") or obj.get("message") or "").strip()
            attempt = obj.get("attempt")
            max_retries = obj.get("max_retries")
            if isinstance(attempt, int) and isinstance(max_retries, int):
                prefix = f"API retry ({attempt}/{max_retries})"
            elif isinstance(attempt, int):
                prefix = f"API retry #{attempt}"
            else:
                prefix = "Retrying API request"
            retry_msg = f"{prefix}: {err_detail}" if err_detail else prefix
            self._session.append_message(
                role="system",
                kind="notice",
                content=retry_msg,
                metadata={"notice_kind": "retry"},
                status="done",
            )
        elif subtype == "task_started":
            task_id = str(obj.get("task_id") or obj.get("taskId") or "").strip()
            tool_use_id = str(obj.get("tool_use_id") or obj.get("toolUseId") or "").strip()
            with self._state_lock:
                if task_id and tool_use_id:
                    self._task_to_tool_use_id[task_id] = tool_use_id
                if tool_use_id:
                    self._background_tool_use_ids.add(tool_use_id)
                msg_id = self._tool_use_map.get(tool_use_id) if tool_use_id else None
            if msg_id:
                existing = self._session.store.get_chat_message(msg_id)
                if existing is not None and existing.status not in ("done", "error"):
                    meta = dict(existing.metadata)
                    if task_id:
                        meta["subagent_task_id"] = task_id
                    meta["subagent_background"] = True
                    self._session.update_message(msg_id, metadata=meta, status="running")
        elif subtype in ("task_progress", "task_updated"):
            task_id = str(obj.get("task_id") or obj.get("taskId") or "").strip()
            tool_use_id = str(obj.get("tool_use_id") or obj.get("toolUseId") or "").strip()
            with self._state_lock:
                if not tool_use_id and task_id:
                    tool_use_id = self._task_to_tool_use_id.get(task_id, "")
                already_settled = bool(tool_use_id and tool_use_id in self._settled_background_tool_use_ids)
                msg_id = self._tool_use_map.get(tool_use_id) if tool_use_id else None
            if msg_id and not already_settled:
                patch = obj.get("patch") if isinstance(obj.get("patch"), dict) else {}
                raw_op = (
                    obj.get("description")
                    or obj.get("summary")
                    or obj.get("last_tool_name")
                    or obj.get("lastToolName")
                    or patch.get("description")
                    or patch.get("summary")
                    or patch.get("last_tool_name")
                    or patch.get("lastToolName")
                    or ""
                )
                op_text = _compact_single_line(raw_op, limit=90)
                existing = self._session.store.get_chat_message(msg_id)
                if existing is not None and existing.status not in ("done", "error"):
                    meta = dict(existing.metadata)
                    if op_text:
                        meta["subagent_current_op"] = op_text
                    self._session.update_message(msg_id, metadata=meta, status="running")
        elif subtype == "task_notification":
            task_id = str(obj.get("task_id") or obj.get("taskId") or "").strip()
            tool_use_id = str(obj.get("tool_use_id") or obj.get("toolUseId") or "").strip()
            with self._state_lock:
                if not tool_use_id and task_id:
                    tool_use_id = self._task_to_tool_use_id.get(task_id, "")
                if tool_use_id:
                    self._background_tool_use_ids.discard(tool_use_id)
                    self._settled_background_tool_use_ids.add(tool_use_id)
                msg_id = self._tool_use_map.get(tool_use_id) if tool_use_id else None
            if msg_id:
                existing = self._session.store.get_chat_message(msg_id)
                if existing is not None:
                    raw_status = str(obj.get("status") or "").strip().lower()
                    settled_status = "error" if raw_status == "failed" else "done"
                    raw_out = obj.get("result")
                    if raw_out is None:
                        raw_out = obj.get("output")
                    if raw_out is None:
                        raw_out = obj.get("summary")
                    out_str = raw_out if isinstance(raw_out, str) else _extract_text_blocks(raw_out)
                    capped_out, truncated = _truncate_tool_output(out_str or "")
                    summary_src = obj.get("summary") or out_str or ""
                    last_msg = _compact_single_line(summary_src, limit=120)
                    meta = dict(existing.metadata)
                    meta["subagent_background"] = True
                    meta["subagent_current_op"] = ""
                    meta["is_error"] = settled_status == "error"
                    if capped_out:
                        meta["output"] = capped_out
                        if truncated:
                            meta["output_truncated"] = True
                    if last_msg:
                        meta["subagent_last_message"] = last_msg
                    self._session.update_message(msg_id, metadata=meta, status=settled_status)
        elif subtype == "status":
            st_val = str(obj.get("status") or "").strip().lower()
            if st_val == "compacting":
                self._session.set_activity("Compacting context...")
            elif not st_val and self._session.activity_snapshot() == "Compacting context...":
                self._session.set_activity("")

    def _handle_event(self, obj: Dict[str, Any]) -> None:
        etype = obj.get("type")
        if etype == "system":
            self._handle_system(obj)
        elif etype == "tool_progress":
            parent_id = self._extract_parent_tool_use_id(obj)
            if not obj.get("isSidechain") and not parent_id:
                tname = str(obj.get("tool_name") or obj.get("toolName") or "").strip()
                if tname:
                    self._session.set_activity(f"Running {tname}...")
        elif etype == "rate_limit_event":
            info = obj.get("rate_limit_info") if isinstance(obj.get("rate_limit_info"), dict) else {}
            rl_status = str(info.get("status") or obj.get("status") or "").strip()
            rl_msg = str(obj.get("message") or info.get("message") or "").strip()
            if rl_status == "allowed" and not rl_msg:
                return
            if not rl_msg:
                rl_msg = f"Rate limit: {rl_status}" if rl_status else "Rate limit notice"
            rl_meta: Dict[str, Any] = {"notice_kind": "rate_limit"}
            if info:
                rl_meta["rate_limit_info"] = info
            self._session.append_message(
                role="system",
                kind="notice",
                content=rl_msg,
                metadata=rl_meta,
                status="done",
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
