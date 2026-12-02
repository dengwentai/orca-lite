from __future__ import annotations

import json
import os
from pathlib import Path
import re
import signal
import subprocess
import threading
from typing import Any, Callable, Dict, Iterator, List, Optional
import uuid

from ..models import AgentType, Attachment, PermissionMode, SessionStatus, ValidationError

StatusCallback = Callable[[str, str, SessionStatus, Optional[int]], None]
SessionUpdatedCallback = Callable[[Dict[str, Any]], None]

_STRIPPED_ENV_KEYS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "TMUX", "TMUX_PANE")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_LEADING_MENTION_RE = re.compile(r"^(?:@\S+\s+)+")
_VALID_PERMISSION_MODES = {m.value for m in PermissionMode}
_CHAT_AGENT_TYPES = {AgentType.CLAUDE.value, AgentType.CODEX.value}
_VALID_EFFORT_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def derive_session_title(text: str, attachments: Optional[List[Attachment]] = None) -> str:
    raw = text.strip()
    if not raw:
        if attachments:
            first_name = (attachments[0].filename or "attachment").strip() or "attachment"
            cleaned = (
                f"Image: {first_name}"
                if len(attachments) == 1
                else f"Images: {first_name} (+{len(attachments) - 1})"
            )
        else:
            return "New Chat"
    else:
        without_mentions = _LEADING_MENTION_RE.sub("", raw).strip()
        cleaned = re.sub(r"\s+", " ", without_mentions or raw).strip()
        if not cleaned:
            return "New Chat"
    if len(cleaned) <= 56:
        return cleaned
    clipped = cleaned[:55].rstrip()
    last_space = clipped.rfind(" ")
    if last_space >= 36:
        clipped = clipped[:last_space].rstrip()
    return f"{clipped}…"


def _validate_env_overrides(env_overrides: Optional[Dict[str, str]]) -> Dict[str, str]:
    clean: Dict[str, str] = {}
    if not env_overrides:
        return clean
    for key, val in env_overrides.items():
        key_str = str(key)
        if not _ENV_KEY_RE.match(key_str):
            raise ValidationError(f"Invalid environment variable name: {key_str}")
        clean[key_str] = str(val)
    return clean


def _build_agent_env(env_overrides: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = os.environ.copy()
    for key in _STRIPPED_ENV_KEYS:
        env.pop(key, None)
    if env_overrides:
        env.update(env_overrides)
    return env


def _relativize_tool_path(raw_path: Any, cwd: str) -> Optional[str]:
    if not isinstance(raw_path, str):
        return None
    candidate = raw_path.strip()
    if not candidate:
        return None
    if not os.path.isabs(candidate):
        norm = os.path.normpath(candidate.replace("\\", "/"))
        if norm in ("", ".") or norm == ".." or norm.startswith("../"):
            return None
        return Path(norm).as_posix()
    if not cwd:
        return None
    try:
        rel = Path(os.path.normpath(candidate)).relative_to(Path(os.path.normpath(cwd)))
        rel_posix = rel.as_posix()
        if rel_posix and rel_posix != ".":
            return rel_posix
    except ValueError:
        pass
    try:
        rel = Path(os.path.realpath(candidate)).relative_to(Path(os.path.realpath(cwd)))
        rel_posix = rel.as_posix()
        if rel_posix and rel_posix != ".":
            return rel_posix
    except (OSError, ValueError):
        pass
    return None


def _extract_tool_file_path(tool_input: Dict[str, Any], cwd: str) -> Optional[str]:
    for key in ("file_path", "path", "target_file", "filename"):
        rel = _relativize_tool_path(tool_input.get(key), cwd)
        if rel:
            return rel
    changes = tool_input.get("changes")
    if isinstance(changes, list):
        for change in changes:
            if isinstance(change, dict):
                rel = _relativize_tool_path(change.get("path") or change.get("file_path"), cwd)
                if rel:
                    return rel
    return None


def _display_tool_path(raw_path: Any, cwd: str) -> str:
    rel = _relativize_tool_path(raw_path, cwd)
    if rel:
        return rel
    return str(raw_path or "")


def _compact_single_line(value: Any, limit: int = 100) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) > limit:
        return text[: limit - 3] + "..."
    return text


def _extract_subagent_tool_meta(tool_name: str, tool_input: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    lower = tool_name.strip().lower()
    if lower not in ("agent", "task"):
        return None
    role = str(
        tool_input.get("subagent_type")
        or tool_input.get("role")
        or tool_input.get("name")
        or ""
    ).strip()
    desc = _compact_single_line(
        tool_input.get("description") or tool_input.get("title") or "",
        limit=100,
    )
    prompt = str(tool_input.get("prompt") or "").strip()
    if not desc and prompt:
        desc = _compact_single_line(prompt, limit=90)
    model = str(tool_input.get("model") or "").strip()
    meta: Dict[str, Any] = {
        "is_subagent": True,
        "subagent_action": "spawn",
        "subagent_role": role or "Subagent",
        "subagent_title": desc or (role or "Subagent task"),
    }
    if model:
        meta["subagent_model"] = model
    if prompt:
        meta["subagent_prompt"] = prompt
    return meta


def _summarize_tool_call(tool_name: str, tool_input: Dict[str, Any], cwd: str = "") -> str:
    lower = tool_name.lower()
    if lower in ("agent", "task"):
        sub_meta = _extract_subagent_tool_meta(tool_name, tool_input) or {}
        role = str(sub_meta.get("subagent_role") or "").strip()
        title = str(sub_meta.get("subagent_title") or "").strip()
        if role and title and title.lower() != role.lower():
            return f"{role}: {title}"
        return title or role or "Subagent"
    if lower in ("read", "view", "read_file"):
        raw_target = tool_input.get("file_path") or tool_input.get("path") or ""
        return f"Read {_display_tool_path(raw_target, cwd)}".strip()
    if lower in ("edit", "multiedit", "write", "write_file", "filechange"):
        raw_target = tool_input.get("file_path") or tool_input.get("path") or ""
        target = _display_tool_path(raw_target, cwd) if raw_target else ""
        if not target and isinstance(tool_input.get("changes"), list):
            paths = [
                _display_tool_path(c.get("path") or c.get("file_path"), cwd)
                for c in tool_input["changes"]
                if isinstance(c, dict) and (c.get("path") or c.get("file_path"))
            ]
            target = ", ".join(paths[:3])
        return f"{tool_name} {target}".strip()
    if lower in ("bash", "shell", "commandexecution"):
        cmd = tool_input.get("command") or tool_input.get("cmd") or ""
        if isinstance(cmd, list):
            cmd = " ".join(str(x) for x in cmd)
        cmd_str = re.sub(r"\s+", " ", str(cmd)).strip()
        if len(cmd_str) > 100:
            cmd_str = cmd_str[:97] + "..."
        return f"Run: {cmd_str}" if cmd_str else "Run command"
    if lower in ("glob", "grep", "search"):
        pattern = tool_input.get("pattern") or tool_input.get("query") or ""
        return f"{tool_name} {pattern}".strip()
    if tool_input:
        preview = json.dumps(tool_input, separators=(",", ":"))
        if len(preview) > 90:
            preview = preview[:87] + "..."
        return f"{tool_name} {preview}"
    return tool_name


def _build_tool_metadata(
    tool_name: str,
    tool_input: Dict[str, Any],
    cwd: str,
    summary: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    resolved_summary = summary if summary is not None else _summarize_tool_call(tool_name, tool_input, cwd=cwd)
    meta: Dict[str, Any] = {
        "tool_name": tool_name,
        "input": tool_input,
        "summary": resolved_summary,
    }
    rel_file = _extract_tool_file_path(tool_input, cwd)
    if rel_file:
        meta["file_path"] = rel_file
    if extra:
        meta.update(extra)
    return meta


def _extract_text_blocks(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                txt = item.get("text") or item.get("content")
                if isinstance(txt, str):
                    parts.append(txt)
        return "\n".join(parts)
    if isinstance(content, dict):
        txt = content.get("text") or content.get("content")
        if isinstance(txt, str):
            return txt
    return ""


def _kill_process_group(proc: subprocess.Popen[Any], timeout: float = 1.5) -> Optional[int]:
    if proc.poll() is not None:
        return proc.returncode
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        return proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        return proc.poll()


def _wait_or_kill_process(proc: subprocess.Popen[Any], timeout: float = 1.5) -> Optional[int]:
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return _kill_process_group(proc, timeout=0.5)


def _close_proc_pipes(proc: subprocess.Popen[Any]) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _spawn_pipe_process(
    argv: List[str],
    cwd: str,
    env_overrides: Optional[Dict[str, str]] = None,
) -> subprocess.Popen[str]:
    return subprocess.Popen(
        argv,
        cwd=cwd,
        env=_build_agent_env(env_overrides),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=1,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )


def _drain_stderr_stream(
    stream: Any,
    tail: List[str],
    lock: threading.Lock,
    max_lines: int = 20,
    max_line_len: Optional[int] = None,
) -> None:
    if stream is None:
        return
    try:
        for line in stream:
            stripped = line.rstrip("\r\n")
            if stripped:
                item = stripped[-max_line_len:] if max_line_len else stripped
                with lock:
                    tail.append(item)
                    if len(tail) > max_lines:
                        del tail[:-max_lines]
    except OSError:
        pass


def _iter_json_stream(stream: Any, stop_event: threading.Event) -> Iterator[Dict[str, Any]]:
    if stream is None:
        return
    try:
        for line in stream:
            if stop_event.is_set():
                break
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except ValueError:
                continue
            if isinstance(obj, dict):
                yield obj
    except OSError:
        pass


def _stop_pipe_process(
    proc: subprocess.Popen[str],
    write_lock: threading.Lock,
    reader_thread: Optional[threading.Thread],
    stderr_thread: Optional[threading.Thread],
) -> Optional[int]:
    with write_lock:
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
    code = _kill_process_group(proc, timeout=1.0)
    cur = threading.current_thread()
    if reader_thread is not None and cur is not reader_thread:
        reader_thread.join(timeout=2.0)
    if stderr_thread is not None and cur is not stderr_thread:
        stderr_thread.join(timeout=1.0)
    _close_proc_pipes(proc)
    return code


class _AppServerUnavailableError(Exception):
    pass


class _AppServerRpcError(_AppServerUnavailableError):
    pass


class _BaseChatAdapter:
    def is_alive(self) -> bool:
        return False

    def start(self) -> None:
        raise NotImplementedError

    def send_user_message(
        self,
        text: str,
        user_msg_id: Optional[str] = None,
        attachments: Optional[List[Attachment]] = None,
    ) -> None:
        raise NotImplementedError

    def validate_steer(self) -> None:
        raise ValidationError("Mid-turn steer is not supported by this adapter")

    def steer(self, text: str, attachments: Optional[List[Attachment]] = None) -> None:
        raise ValidationError("Mid-turn steer is not supported by this adapter")

    def rewind(self, anchor: Optional[str] = None) -> bool:
        return False

    def resolve_approval(self, request_id: str, decision: str, message: str = "") -> None:
        raise ValidationError("No active approval handler for this adapter")

    def interrupt(self) -> None:
        pass

    def stop(self) -> Optional[int]:
        return None
