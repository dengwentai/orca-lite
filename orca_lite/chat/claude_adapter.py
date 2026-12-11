from __future__ import annotations

import base64
import os
import re
import signal
import subprocess
import threading
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple

from ..models import (
    Attachment,
    ChatMessage,
    NotFoundError,
    PendingApproval,
    PermissionMode,
    SessionStatus,
    ValidationError,
    new_id,
    resolve_binary,
    utc_now_iso,
)
from .common import (
    _build_claude_tool_use_meta,
    _build_context_usage,
    _compact_single_line,
    _extract_claude_envelope_meta,
    _extract_claude_parent_tool_use_id,
    _extract_reasoning_headline,
    _extract_text_blocks,
    _format_turn_summary_content,
    _match_question_answers,
    _normalize_questions,
    _normalize_todos,
    _sum_claude_usage_tokens,
    _summarize_tool_call,
    _truncate_tool_output,
    build_orca_ctl_pointer,
)
from .process import (
    _BaseChatAdapter,
    _drain_stderr_stream,
    _finalize_pipe_process,
    _iter_json_stream,
    _spawn_pipe_process,
    _stop_pipe_process,
    _write_json_line,
)

if TYPE_CHECKING:
    from .session import ChatSession


class ClaudeStreamAdapter(_BaseChatAdapter):
    def __init__(self, session: ChatSession, env_overrides: Optional[Dict[str, str]] = None) -> None:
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

    def _reset_runtime_tracking_unlocked(self) -> None:
        self._last_primary_usage.clear()
        self._last_primary_model = ""
        self._context_window = 0
        self._task_to_tool_use_id.clear()
        self._background_tool_use_ids.clear()
        self._settled_background_tool_use_ids.clear()

    def _build_argv(self, resume_at_uuid: Optional[str] = None) -> List[str]:
        claude_bin = resolve_binary("claude")
        if not claude_bin:
            raise ValidationError("Executable not found on PATH: claude")
        rec = self._session.record
        argv = [
            claude_bin, "-p", "--input-format", "stream-json",
            "--output-format", "stream-json", "--verbose", "--include-partial-messages",
        ]
        if rec.aside_anchor_session_id:
            argv.extend(["--tools", "Read,Glob,Grep", "--strict-mcp-config", "--dangerously-skip-permissions"])
        elif rec.permission_mode == PermissionMode.FULL.value:
            argv.append("--dangerously-skip-permissions")
        else:
            argv.extend(["--permission-prompt-tool", "stdio", "--permission-mode", "plan"])
        if rec.model:
            argv.extend(["--model", rec.model])
        if rec.reasoning_effort:
            argv.extend(["--effort", rec.reasoning_effort])
        if not rec.aside_anchor_session_id and self._env_overrides.get("ORCA_LITE_URL"):
            argv.extend(["--append-system-prompt", build_orca_ctl_pointer()])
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
            self._reset_runtime_tracking_unlocked()
        resume_at_uuid = self._session.consume_resume_at_uuid()
        try:
            argv = self._build_argv(resume_at_uuid=resume_at_uuid)
            proc = _spawn_pipe_process(argv, self._session.record.cwd, self._env_overrides)
        except Exception as exc:
            if resume_at_uuid:
                self._session.set_resume_at_uuid(resume_at_uuid)
            if isinstance(exc, OSError):
                raise ValidationError(f"Failed to launch claude: {exc}") from exc
            raise
        with self._state_lock:
            self._proc = proc

        sid = self._session.record.id
        self._reader_thread = threading.Thread(
            target=self._read_stdout, args=(proc,), name=f"orca-claude-out-{sid}", daemon=True
        )
        self._stderr_thread = threading.Thread(
            target=self._read_stderr, args=(proc,), name=f"orca-claude-err-{sid}", daemon=True
        )
        self._reader_thread.start()
        self._stderr_thread.start()

    def _write_line(self, payload: Dict[str, Any], *, timeout: Optional[float] = None) -> None:
        _write_json_line(
            self._write_lock,
            self._proc,
            payload,
            ValidationError,
            "Claude process is not running",
            "Failed writing to claude stdin",
            timeout=timeout,
        )

    def _build_user_content(self, text: str, attachments: Optional[List[Attachment]] = None) -> Any:
        if not attachments:
            return text
        blocks: List[Dict[str, Any]] = []
        for att in attachments:
            try:
                with open(att.disk_path, "rb") as fh:
                    raw = fh.read()
            except OSError as exc:
                raise ValidationError(f"Attachment file unreadable: {att.id}") from exc
            blocks.append({
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": att.media_type,
                    "data": base64.b64encode(raw).decode("ascii"),
                },
            })
        if text:
            blocks.append({"type": "text", "text": text})
        return blocks

    def send_user_message(
        self, text: str, user_msg_id: Optional[str] = None, attachments: Optional[List[Attachment]] = None
    ) -> None:
        content = self._build_user_content(text, attachments)
        if not self.is_alive():
            raise ValidationError("Claude process is not running")
        self._write_line({"type": "user", "message": {"role": "user", "content": content}})

    def validate_steer(self) -> None:
        if not self.is_alive():
            raise ValidationError("Claude process is not running")

    def steer(self, text: str, attachments: Optional[List[Attachment]] = None) -> None:
        self.validate_steer()
        self._write_line({"type": "user", "message": {"role": "user", "content": self._build_user_content(text, attachments)}})

    def rewind(self, anchor: Optional[str] = None) -> bool:
        self.stop()
        with self._state_lock:
            self._stream_blocks.clear()
            self._turn_streamed.clear()
            self._tool_use_map.clear()
            self._approval_inputs.clear()
            self._reset_runtime_tracking_unlocked()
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
                matched = _match_question_answers(questions, answers, key_by="question")
                normalized_answers = {
                    k: (
                        ", ".join(str(x).strip() for x in v if x is not None and str(x).strip())
                        if isinstance(v, list)
                        else str(v)
                    )
                    for k, v in matched.items()
                }
                resp_payload: Dict[str, Any] = {
                    "behavior": "allow",
                    "updatedInput": {**orig_input, "answers": normalized_answers},
                }
            else:
                resp_payload = {"behavior": "allow", "updatedInput": orig_input}
                if decision == "allow_session" and suggestions:
                    updated_perms = [
                        {**item, "destination": "session"}
                        for item in suggestions
                        if isinstance(item, dict)
                    ]
                    if updated_perms:
                        resp_payload["updatedPermissions"] = updated_perms
        else:
            resp_payload = {"behavior": "deny", "message": message or "Denied by user"}

        self._write_line({
            "type": "control_response",
            "response": {"subtype": "success", "request_id": request_id, "response": resp_payload},
        })
        with self._state_lock:
            self._approval_inputs.pop(request_id, None)
        if (
            kind == "plan"
            and decision in ("allow", "allow_session")
            and self._session.record.permission_mode == PermissionMode.READ_ONLY.value
        ):
            try:
                self._write_line({
                    "type": "control_request",
                    "request_id": new_id(),
                    "request": {"subtype": "set_permission_mode", "mode": "bypassPermissions"},
                })
            except ValidationError:
                pass
            self._session.update_record_fields(permission_mode=PermissionMode.FULL.value)

    def interrupt(self) -> None:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        try:
            self._write_line(
                {
                    "type": "control_request",
                    "request_id": new_id(),
                    "request": {"subtype": "interrupt"},
                },
                timeout=0.5,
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
        with self._state_lock:
            proc = self._proc
            self._approval_inputs.clear()
        if proc is None:
            return None
        code = _stop_pipe_process(proc, self._write_lock, self._reader_thread, self._stderr_thread)
        with self._state_lock:
            if self._proc is proc:
                self._proc = None
        return code

    def _read_stderr(self, proc: subprocess.Popen[str]) -> None:
        _drain_stderr_stream(proc.stderr, self._stderr_tail, self._state_lock)

    def _append_notice(
        self, content: str, notice_kind: str, extra_meta: Optional[Dict[str, Any]] = None
    ) -> None:
        meta: Dict[str, Any] = {"notice_kind": notice_kind}
        if extra_meta:
            meta.update(extra_meta)
        self._session.append_message(role="system", kind="notice", content=content, metadata=meta, status="done")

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

    def _record_stream_block(
        self, block_key: Tuple[str, int], parent_id: str, kind: str, msg_id: str, content: str
    ) -> Dict[str, Any]:
        blk = {"msg_id": msg_id, "kind": kind, "content": content}
        with self._state_lock:
            self._stream_blocks[block_key] = blk
            bucket = self._turn_streamed.setdefault(parent_id, {"text": [], "thinking": []})
            bucket[kind].append(msg_id)
        return blk

    def _upsert_tool_use(
        self,
        tool_id: str,
        tool_name: str,
        tool_input: Dict[str, Any],
        parent_id: str,
        *,
        uuid_str: str = "",
        update_existing: bool = False,
    ) -> None:
        summary, meta, is_bg = _build_claude_tool_use_meta(
            tool_id, tool_name, tool_input, self._session.record.cwd, parent_id=parent_id, uuid_str=uuid_str
        )
        with self._state_lock:
            if is_bg:
                self._background_tool_use_ids.add(tool_id)
            existing_msg_id = self._tool_use_map.get(tool_id)
        if existing_msg_id:
            if update_existing:
                self._session.update_message(existing_msg_id, content=summary, metadata=meta, status="running")
            return
        msg = self._session.append_message(
            role="assistant", kind="tool_use", content=summary, metadata=meta, status="running"
        )
        with self._state_lock:
            self._tool_use_map[tool_id] = msg.id

    @staticmethod
    def _activity_for_claude_tool(tool_name: str) -> str:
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
        parent_id = _extract_claude_parent_tool_use_id(obj)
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
                    self._session.set_activity(_extract_reasoning_headline(initial) or "Thinking...")
                if initial.strip():
                    msg = self._session.append_message(
                        role="assistant", kind=cb_type, content=initial, metadata=child_meta, status="streaming"
                    )
                    self._record_stream_block(block_key, parent_id, cb_type, msg.id, initial)
            elif cb_type == "tool_use":
                tool_id = str(cb.get("id") or new_id())
                tool_name = str(cb.get("name") or "tool")
                tool_input = cb.get("input") if isinstance(cb.get("input"), dict) else {}
                if not parent_id:
                    self._session.set_activity(self._activity_for_claude_tool(tool_name))
                self._upsert_tool_use(tool_id, tool_name, tool_input, parent_id, update_existing=False)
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
                    role="assistant", kind=kind, content="", metadata=child_meta, status="streaming"
                )
                blk = self._record_stream_block(block_key, parent_id, kind, msg.id, "")
            blk["content"] += chunk
            self._session.emit_message_delta(blk["msg_id"], "content", chunk, blk["content"])
            if dtype == "thinking_delta" and not parent_id:
                self._session.set_activity(_extract_reasoning_headline(blk["content"]) or "Thinking...")
        elif etype == "content_block_stop":
            with self._state_lock:
                blk = self._stream_blocks.pop(block_key, None)
            if blk is not None:
                self._session.update_message(blk["msg_id"], content=blk["content"], status="done")

    def _update_streamed_assistant_block(
        self, msg_id: str, text_val: str, uuid_str: str, parent_id: str
    ) -> None:
        if not uuid_str and not parent_id:
            self._session.update_message(msg_id, content=text_val, status="done")
            return

        def _apply_meta(meta: Dict[str, Any], _existing: ChatMessage) -> None:
            if parent_id:
                meta["parent_tool_use_id"] = parent_id
            elif uuid_str:
                meta["provider_uuid"] = uuid_str

        self._session.patch_message_metadata(msg_id, _apply_meta, content=text_val, status="done")

    def _handle_assistant(self, obj: Dict[str, Any]) -> None:
        message = obj.get("message")
        if not isinstance(message, dict):
            return
        blocks = message.get("content")
        if not isinstance(blocks, list):
            return

        parent_id, is_sidechain, uuid_str, raw_base_meta = _extract_claude_envelope_meta(obj, message)
        base_meta: Optional[Dict[str, Any]] = raw_base_meta or None
        if not is_sidechain:
            raw_msg_model = message.get("model")
            if isinstance(raw_msg_model, str) and raw_msg_model.strip():
                with self._state_lock:
                    self._last_primary_model = raw_msg_model.strip()
        raw_usage = message.get("usage")
        if not is_sidechain and isinstance(raw_usage, dict):
            msg_usage = dict(raw_usage)
            used = _sum_claude_usage_tokens(msg_usage)
            with self._state_lock:
                self._last_primary_usage = msg_usage
                cw = self._context_window
            if cw > 0 and used > 0:
                self._session.set_context_usage(_build_context_usage(used, cw))

        self._finalize_open_streams(parent_id=parent_id)
        with self._state_lock:
            bucket = self._turn_streamed.pop(parent_id, {"text": [], "thinking": []})
            streamed_by_kind = {
                "text": list(bucket.get("text") or []),
                "thinking": list(bucket.get("thinking") or []),
            }

        indices = {"text": 0, "thinking": 0}
        for block in blocks:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype in ("thinking", "text"):
                text_val = str(block.get(btype) or "")
                if not text_val.strip():
                    continue
                streamed_ids = streamed_by_kind[btype]
                if indices[btype] < len(streamed_ids):
                    msg_id = streamed_ids[indices[btype]]
                    indices[btype] += 1
                    self._update_streamed_assistant_block(msg_id, text_val, uuid_str, parent_id)
                else:
                    self._session.append_message(
                        role="assistant", kind=btype, content=text_val, metadata=base_meta, status="done"
                    )
            elif btype == "tool_use":
                tool_id = str(block.get("id") or new_id())
                tool_name = str(block.get("name") or "tool")
                tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                if tool_name == "TodoWrite" and not parent_id and isinstance(tool_input.get("todos"), list):
                    self._session.set_todos(_normalize_todos(tool_input["todos"]))
                self._upsert_tool_use(tool_id, tool_name, tool_input, parent_id, uuid_str=uuid_str, update_existing=True)

    def _handle_user(self, obj: Dict[str, Any]) -> None:
        message = obj.get("message")
        if not isinstance(message, dict):
            return
        blocks = message.get("content")
        if not isinstance(blocks, list):
            return
        parent_id = _extract_claude_parent_tool_use_id(obj)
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
                discard_bg = False

                def _apply_result(meta: Dict[str, Any], existing: ChatMessage) -> Any:
                    nonlocal discard_bg
                    if is_settled_bg or (
                        bool(meta.get("subagent_background")) and existing.status in ("done", "error")
                    ):
                        meta["subagent_launch_note"] = output_text
                        return None
                    if is_bg and not is_error:
                        meta["subagent_launch_note"] = output_text
                        return "running"
                    if is_bg:
                        discard_bg = True
                    meta["output"] = output_text
                    meta["is_error"] = is_error
                    if truncated:
                        meta["output_truncated"] = True
                    return "error" if is_error else "done"

                self._session.patch_message_metadata(target_msg_id, _apply_result)
                if discard_bg:
                    with self._state_lock:
                        self._background_tool_use_ids.discard(tool_use_id)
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
        request_id = str(obj.get("request_id") or new_id())
        req = obj.get("request")
        if not isinstance(req, dict) or str(req.get("subtype") or "") != "can_use_tool":
            return
        parent_id = _extract_claude_parent_tool_use_id(obj) or _extract_claude_parent_tool_use_id(req)
        tool_name = str(req.get("tool_name") or req.get("toolName") or "tool")
        tool_input = req.get("input") if isinstance(req.get("input"), dict) else {}
        raw_suggestions = req.get("permission_suggestions")
        if raw_suggestions is None:
            raw_suggestions = req.get("permissionSuggestions")
        suggestions = [dict(s) for s in raw_suggestions if isinstance(s, dict)] if isinstance(raw_suggestions, list) else []

        kind, questions, plan_text = "approval", [], ""
        allow_session_supported = len(suggestions) > 0
        suffix = " (Subagent)" if parent_id else ""
        if tool_name == "AskUserQuestion":
            kind, allow_session_supported = "question", False
            questions = _normalize_questions(tool_input.get("questions"))
            title = f"Question{suffix}"
            summary = questions[0]["question"] if questions else "Waiting for your answer"
        elif tool_name == "ExitPlanMode":
            kind, allow_session_supported = "plan", False
            plan_text = str(tool_input.get("plan") or "")
            title = f"Review Plan{suffix}"
            summary = _compact_single_line(plan_text, limit=100) if plan_text.strip() else "Approve implementation plan"
        else:
            title = f"Approve {tool_name}{suffix}"
            summary = _summarize_tool_call(tool_name, tool_input, cwd=self._session.record.cwd)

        with self._state_lock:
            self._approval_inputs[request_id] = {
                "tool_name": tool_name,
                "input": tool_input,
                "suggestions": suggestions,
                "kind": kind,
                "questions": questions,
            }
        self._session.register_approval(
            PendingApproval(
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
        )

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
            if key:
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
                if cw > 0 and (
                    entry_key.startswith(f"claude-{norm}") or f"-{norm}-" in entry_key or entry_key.endswith(f"-{norm}")
                ):
                    return cw
        return next((cw for _, cw in normalized_entries if cw > 0), 0)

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
            self._session.set_context_usage(
                _build_context_usage(_sum_claude_usage_tokens(source_usage), ctx_window)
            )

    def _handle_result(self, obj: Dict[str, Any]) -> None:
        self._finalize_open_streams()
        with self._state_lock:
            self._turn_streamed.clear()
            self._approval_inputs.clear()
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
                self._session.append_message(role="assistant", kind="error", content=err_clean, status="error")
        duration_ms = obj.get("duration_ms")
        cost_usd = obj.get("total_cost_usd")
        if cost_usd is None:
            cost_usd = obj.get("cost_usd")
        usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
        self._update_context_usage_from_result(obj, usage)
        summary_text = _format_turn_summary_content(
            duration_ms, cost_usd, is_interrupted=is_interrupted, is_error=is_error
        )
        summary_meta: Dict[str, Any] = {
            "duration_ms": duration_ms,
            "cost_usd": cost_usd,
            "usage": usage,
            "session_id": sid or self._session.record.provider_session_id,
            "subtype": subtype,
            "is_error": is_error,
            "is_interrupted": is_interrupted,
        }
        if isinstance(obj.get("num_turns"), int):
            summary_meta["num_turns"] = obj["num_turns"]
        for tok_key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
            if isinstance(usage.get(tok_key), int):
                summary_meta[tok_key] = usage[tok_key]
        self._session.append_message(
            role="system",
            kind="turn_summary",
            content=summary_text,
            metadata=summary_meta,
            status="error" if is_error else "done",
        )
        self._session.clear_pending_approvals()
        self._session.set_status(SessionStatus.IDLE)

    def _resolve_task_target(
        self, obj: Dict[str, Any], *, register_bg: bool = False, settle: bool = False, skip_settled: bool = False
    ) -> Tuple[str, Optional[str]]:
        task_id = str(obj.get("task_id") or obj.get("taskId") or "").strip()
        tool_use_id = str(obj.get("tool_use_id") or obj.get("toolUseId") or "").strip()
        with self._state_lock:
            if register_bg:
                if task_id and tool_use_id:
                    self._task_to_tool_use_id[task_id] = tool_use_id
                if tool_use_id:
                    self._background_tool_use_ids.add(tool_use_id)
            else:
                if not tool_use_id and task_id:
                    tool_use_id = self._task_to_tool_use_id.get(task_id, "")
                if settle and tool_use_id:
                    self._background_tool_use_ids.discard(tool_use_id)
                    self._settled_background_tool_use_ids.add(tool_use_id)
            if skip_settled and tool_use_id and tool_use_id in self._settled_background_tool_use_ids:
                return task_id, None
            return task_id, self._tool_use_map.get(tool_use_id) if tool_use_id else None

    def _handle_system(self, obj: Dict[str, Any]) -> None:
        subtype = obj.get("subtype")
        if subtype == "init":
            sid, model = obj.get("session_id"), obj.get("model")
            self._session.update_provider_metadata(
                provider_session_id=sid if isinstance(sid, str) else None,
                resolved_model=model if isinstance(model, str) else None,
            )
        elif subtype == "compact_boundary":
            self._append_notice("Context compacted", "compaction")
        elif subtype == "api_retry":
            err_detail = str(obj.get("error") or obj.get("message") or "").strip()
            attempt, max_retries = obj.get("attempt"), obj.get("max_retries")
            if isinstance(attempt, int) and isinstance(max_retries, int):
                prefix = f"API retry ({attempt}/{max_retries})"
            elif isinstance(attempt, int):
                prefix = f"API retry #{attempt}"
            else:
                prefix = "Retrying API request"
            self._append_notice(f"{prefix}: {err_detail}" if err_detail else prefix, "retry")
        elif subtype == "task_started":
            task_id, msg_id = self._resolve_task_target(obj, register_bg=True)
            if msg_id:
                def _on_started(meta: Dict[str, Any], existing: ChatMessage) -> Any:
                    if existing.status in ("done", "error"):
                        return False
                    if task_id:
                        meta["subagent_task_id"] = task_id
                    meta["subagent_background"] = True
                    return "running"

                self._session.patch_message_metadata(msg_id, _on_started)
        elif subtype in ("task_progress", "task_updated"):
            _, msg_id = self._resolve_task_target(obj, skip_settled=True)
            if msg_id:
                patch = obj.get("patch") if isinstance(obj.get("patch"), dict) else {}
                raw_op = (
                    obj.get("description") or obj.get("summary")
                    or obj.get("last_tool_name") or obj.get("lastToolName")
                    or patch.get("description") or patch.get("summary")
                    or patch.get("last_tool_name") or patch.get("lastToolName") or ""
                )
                op_text = _compact_single_line(raw_op, limit=90)

                def _on_progress(meta: Dict[str, Any], existing: ChatMessage) -> Any:
                    if existing.status in ("done", "error"):
                        return False
                    if op_text:
                        meta["subagent_current_op"] = op_text
                    return "running"

                self._session.patch_message_metadata(msg_id, _on_progress)
        elif subtype == "task_notification":
            _, msg_id = self._resolve_task_target(obj, settle=True)
            if msg_id:
                settled_status = "error" if str(obj.get("status") or "").strip().lower() == "failed" else "done"
                raw_out = obj.get("result")
                if raw_out is None:
                    raw_out = obj.get("output")
                if raw_out is None:
                    raw_out = obj.get("summary")
                out_str = raw_out if isinstance(raw_out, str) else _extract_text_blocks(raw_out)
                capped_out, truncated = _truncate_tool_output(out_str or "")
                last_msg = _compact_single_line(obj.get("summary") or out_str or "", limit=120)

                def _on_done(meta: Dict[str, Any], _existing: ChatMessage) -> Any:
                    meta["subagent_background"] = True
                    meta["subagent_current_op"] = ""
                    meta["is_error"] = settled_status == "error"
                    if capped_out:
                        meta["output"] = capped_out
                        if truncated:
                            meta["output_truncated"] = True
                    if last_msg:
                        meta["subagent_last_message"] = last_msg
                    return settled_status

                self._session.patch_message_metadata(msg_id, _on_done)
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
            if not obj.get("isSidechain") and not _extract_claude_parent_tool_use_id(obj):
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
            self._append_notice(rl_msg, "rate_limit", {"rate_limit_info": info} if info else None)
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

    def _read_stdout(self, proc: subprocess.Popen[str]) -> None:
        if proc.stdout is None:
            return
        try:
            for obj in _iter_json_stream(proc.stdout, self._stop_event):
                self._handle_event(obj)
        finally:
            self._finalize_open_streams()
            exit_code, err_text = _finalize_pipe_process(
                proc, self._write_lock, self._stop_event, self._stderr_thread, self._state_lock, self._stderr_tail
            )
            with self._state_lock:
                is_current = self._proc is proc
                if is_current:
                    self._approval_inputs.clear()
            if not self._stop_event.is_set() and is_current:
                self._session.on_adapter_exit(self, exit_code, err_text)
