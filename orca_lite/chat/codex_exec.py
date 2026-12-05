from __future__ import annotations

import json
import sqlite3
import subprocess
import threading
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set

from ..models import (
    Attachment,
    ConflictError,
    PermissionMode,
    SessionStatus,
    ValidationError,
    new_id,
    resolve_binary,
)
from .codex_items import (
    _codex_orca_ctl_shell_config,
    _codex_permission_policy,
    _is_codex_item_failed,
    _normalize_codex_rollout_item,
)
from .common import _summarize_codex_item_data, build_orca_ctl_pointer
from .process import (
    _AppServerRpcError,
    _AppServerUnavailableError,
    _BaseChatAdapter,
    _close_proc_pipes,
    _drain_stderr_stream,
    _iter_json_stream,
    _kill_process_group,
    _run_codex_app_server_rpc,
    _spawn_pipe_process,
    _wait_or_kill_process,
)

if TYPE_CHECKING:
    from .session import ChatSession


class CodexExecAdapter(_BaseChatAdapter):
    def __init__(self, session: ChatSession, env_overrides: Optional[Dict[str, str]] = None) -> None:
        self._session = session
        self._env_overrides = dict(env_overrides or {})
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._worker: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._interrupted = threading.Event()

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
        is_resume = bool(rec.provider_session_id)
        perm_flags: List[str] = []
        if rec.permission_mode == PermissionMode.READ_ONLY.value:
            if is_resume:
                perm_flags.extend(["-c", 'sandbox_mode="read-only"'])
            else:
                perm_flags.extend(["--sandbox", "read-only"])
        else:
            perm_flags.append("--dangerously-bypass-approvals-and-sandbox")
        if rec.reasoning_effort:
            perm_flags.extend(["-c", f'model_reasoning_effort="{rec.reasoning_effort}"'])
        ctl_cfg = _codex_orca_ctl_shell_config(self._session.is_orca_ctl_enabled(), self._env_overrides)
        if ctl_cfg is not None:
            perm_flags.extend(["-c", f"developer_instructions={json.dumps(build_orca_ctl_pointer())}"])
            for cfg_key, cfg_val in ctl_cfg.items():
                perm_flags.extend(["-c", f"{cfg_key}={json.dumps(cfg_val)}"])
        image_flags: List[str] = []
        for att in attachments or []:
            image_flags.extend(["--image", att.disk_path])
        if is_resume:
            argv = [codex_bin, "exec", "resume", "--json"]
            if rec.model:
                argv.extend(["--model", rec.model])
            return argv + perm_flags + image_flags + ["--", rec.provider_session_id, "-"]
        argv = [codex_bin, "exec", "--json", "--cd", rec.cwd]
        if rec.model:
            argv.extend(["--model", rec.model])
        return argv + perm_flags + image_flags + ["--", "-"]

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
            self._interrupted.clear()
            worker = threading.Thread(
                target=self._run_turn,
                args=(argv, text),
                name=f"orca-codex-exec-{self._session.record.id}",
                daemon=True,
            )
            self._worker = worker
            worker.start()

    def _handle_exec_event(
        self,
        obj: Dict[str, Any],
        item_msgs: Dict[str, str],
        open_item_ids: Set[str],
    ) -> bool:
        etype = str(obj.get("type") or "")
        if etype == "thread.started":
            tid = obj.get("thread_id") or obj.get("threadId")
            if isinstance(tid, str) and tid:
                self._session.update_provider_metadata(provider_session_id=tid)
            return False
        if etype in ("item.started", "item.updated", "item.completed"):
            raw_item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
            item = _normalize_codex_rollout_item(raw_item)
            itype = str(item.get("type") or "")
            if itype in ("userMessage", "contextCompaction"):
                return False
            item_id = str(item.get("id") or new_id())
            existing_id = item_msgs.get(item_id)
            is_completed = etype == "item.completed"
            kind, content, meta = _summarize_codex_item_data(
                item,
                cwd=self._session.record.cwd,
                item_id=item_id,
                allow_empty_text=bool(existing_id),
                is_completed=is_completed,
            )
            if kind == "skip":
                return False
            if is_completed:
                status = "error" if _is_codex_item_failed(item, meta) else "done"
            else:
                status = "running" if kind == "tool_use" else "streaming"
            if existing_id:
                self._session.update_message(
                    existing_id, content=content, metadata=meta or None, status=status
                )
                msg_id = existing_id
            else:
                msg = self._session.append_message(
                    role="assistant", kind=kind, content=content, metadata=meta, status=status
                )
                item_msgs[item_id] = msg.id
                msg_id = msg.id
            if status in ("done", "error"):
                open_item_ids.discard(msg_id)
            else:
                open_item_ids.add(msg_id)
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
            with self._lock:
                if self._worker is threading.current_thread():
                    self._worker = None
            self._session.append_message(
                role="assistant", kind="error", content=f"Failed to launch codex exec: {exc}", status="error"
            )
            self._session.set_status(SessionStatus.IDLE)
            return

        with self._lock:
            if self._interrupted.is_set() or self._stop_event.is_set():
                self._interrupted.clear()
                aborted = True
            else:
                self._proc = proc
                aborted = False
        if aborted:
            _kill_process_group(proc, timeout=0.5)
            _close_proc_pipes(proc)
            with self._lock:
                if self._worker is threading.current_thread():
                    self._worker = None
            if not self._stop_event.is_set():
                self._session.set_status(SessionStatus.IDLE)
            return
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
        open_item_ids: Set[str] = set()
        turn_completed = False
        try:
            if proc.stdin is not None:
                proc.stdin.write(text or " ")
                proc.stdin.close()
            for obj in _iter_json_stream(proc.stdout, self._stop_event):
                if self._handle_exec_event(obj, item_msgs, open_item_ids):
                    turn_completed = True
        except (OSError, ValueError):
            pass
        finally:
            for msg_id in list(open_item_ids):
                try:
                    self._session.update_message(msg_id, status="done")
                except (sqlite3.Error, OSError):
                    pass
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
                if self._worker is threading.current_thread():
                    self._worker = None
                was_interrupted = self._interrupted.is_set()
                self._interrupted.clear()
            if not self._stop_event.is_set():
                if not turn_completed and not was_interrupted and code != 0:
                    self._session.append_message(
                        role="assistant",
                        kind="error",
                        content=stderr_text or f"codex exec exited with code {code}",
                        status="error",
                    )
                self._session.set_status(SessionStatus.IDLE)

    def interrupt(self) -> None:
        with self._lock:
            self._interrupted.set()
            proc = self._proc
        if proc is not None and proc.poll() is None:
            _kill_process_group(proc, timeout=0.5)

    def stop(self) -> Optional[int]:
        self._stop_event.set()
        with self._lock:
            proc = self._proc
            self._proc = None
            worker = self._worker
        code = _kill_process_group(proc, timeout=1.0) if proc is not None else None
        if worker is not None and threading.current_thread() is not worker:
            worker.join(timeout=2.0)
        return code


def fork_codex_thread(
    cwd: str,
    source_thread_id: str,
    permission_mode: str = PermissionMode.FULL.value,
    model: str = "",
    last_turn_id: Optional[str] = None,
    env_overrides: Optional[Dict[str, str]] = None,
) -> str:
    codex_bin = resolve_binary("codex")
    if not codex_bin:
        raise ValidationError("Executable not found on PATH: codex")
    approval_policy, sandbox = _codex_permission_policy(permission_mode)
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
