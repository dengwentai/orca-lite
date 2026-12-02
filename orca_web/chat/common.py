from __future__ import annotations

import difflib
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
import uuid

from .. import __version__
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


_MAX_TOOL_OUTPUT_BYTES = 131072
_MAX_TOOL_DIFF_CHARS = 32768


def _truncate_tool_output(text: str, max_bytes: int = _MAX_TOOL_OUTPUT_BYTES) -> Tuple[str, bool]:
    if not text:
        return "", False
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text, False
    tail = raw[-max_bytes:]
    while tail and (tail[0] & 0xC0) == 0x80:
        tail = tail[1:]
    return tail.decode("utf-8", errors="replace"), True


def _cap_diff_text(diff_text: str, max_chars: int = _MAX_TOOL_DIFF_CHARS) -> str:
    if len(diff_text) <= max_chars:
        return diff_text
    return diff_text[:max_chars] + "\n... (diff truncated)"


def _unified_diff_stats(old_text: str, new_text: str, label: str) -> Tuple[int, int, str]:
    file_label = label or "file"
    lines = list(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=f"a/{file_label}",
            tofile=f"b/{file_label}",
            lineterm="",
        )
    )
    additions = 0
    deletions = 0
    for line in lines:
        if line.startswith("+") and not line.startswith("+++"):
            additions += 1
        elif line.startswith("-") and not line.startswith("---"):
            deletions += 1
    return additions, deletions, "\n".join(lines)


def _compute_edit_diff_stats(tool_name: str, tool_input: Dict[str, Any], cwd: str) -> Dict[str, Any]:
    lower = tool_name.strip().lower()
    if lower == "edit":
        old_str = tool_input.get("old_string")
        new_str = tool_input.get("new_string")
        if isinstance(old_str, str) and isinstance(new_str, str):
            label = _display_tool_path(tool_input.get("file_path") or tool_input.get("path") or "", cwd)
            adds, dels, diff_str = _unified_diff_stats(old_str, new_str, label)
            return {"additions": adds, "deletions": dels, "diff": _cap_diff_text(diff_str)}
        return {}
    if lower == "multiedit":
        edits = tool_input.get("edits")
        if not isinstance(edits, list):
            return {}
        label = _display_tool_path(tool_input.get("file_path") or tool_input.get("path") or "", cwd)
        total_adds = 0
        total_dels = 0
        diff_parts: List[str] = []
        matched = False
        for edit in edits:
            if not isinstance(edit, dict):
                continue
            old_str = edit.get("old_string")
            new_str = edit.get("new_string")
            if isinstance(old_str, str) and isinstance(new_str, str):
                matched = True
                adds, dels, diff_str = _unified_diff_stats(old_str, new_str, label)
                total_adds += adds
                total_dels += dels
                if diff_str:
                    diff_parts.append(diff_str)
        if not matched:
            return {}
        return {
            "additions": total_adds,
            "deletions": total_dels,
            "diff": _cap_diff_text("\n".join(diff_parts)),
        }
    if lower in ("write", "write_file"):
        content = tool_input.get("content")
        if isinstance(content, str):
            label = _display_tool_path(tool_input.get("file_path") or tool_input.get("path") or "", cwd)
            adds, dels, diff_str = _unified_diff_stats("", content, label)
            return {"additions": adds, "deletions": dels, "diff": _cap_diff_text(diff_str)}
        return {}
    if lower == "filechange":
        changes = tool_input.get("changes")
        if not isinstance(changes, list):
            return {}
        total_adds = 0
        total_dels = 0
        diff_parts = []
        for change in changes:
            if not isinstance(change, dict):
                continue
            raw_diff = change.get("diff")
            if not isinstance(raw_diff, str) or not raw_diff:
                continue
            diff_parts.append(raw_diff)
            for line in raw_diff.splitlines():
                if line.startswith("+") and not line.startswith("+++"):
                    total_adds += 1
                elif line.startswith("-") and not line.startswith("---"):
                    total_dels += 1
        if not diff_parts:
            return {}
        return {
            "additions": total_adds,
            "deletions": total_dels,
            "diff": _cap_diff_text("\n".join(diff_parts)),
        }
    return {}


def _normalize_questions(raw_questions: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_questions, list):
        return []
    result: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw_questions):
        if not isinstance(item, dict):
            continue
        question_text = str(item.get("question") or "").strip()
        raw_id = item.get("id")
        qid = str(raw_id).strip() if isinstance(raw_id, str) and raw_id.strip() else (question_text or f"q_{idx}")
        header = str(item.get("header") or "").strip()
        multi_select = bool(
            item.get("multi_select") if "multi_select" in item else item.get("multiSelect", False)
        )
        if "allow_other" in item:
            allow_other = bool(item.get("allow_other"))
        elif "isOther" in item:
            allow_other = bool(item.get("isOther"))
        elif "allowOther" in item:
            allow_other = bool(item.get("allowOther"))
        else:
            allow_other = True
        is_secret = bool(item.get("is_secret") if "is_secret" in item else item.get("isSecret", False))
        raw_options = item.get("options")
        options: List[Dict[str, str]] = []
        if isinstance(raw_options, list):
            for opt in raw_options:
                if isinstance(opt, dict):
                    label = str(opt.get("label") or opt.get("value") or "").strip()
                    if not label:
                        continue
                    options.append(
                        {
                            "label": label,
                            "description": str(opt.get("description") or "").strip(),
                        }
                    )
                elif isinstance(opt, str) and opt.strip():
                    options.append({"label": opt.strip(), "description": ""})
        result.append(
            {
                "id": qid,
                "header": header,
                "question": question_text or header or qid,
                "multi_select": multi_select,
                "allow_other": allow_other,
                "is_secret": is_secret,
                "options": options,
            }
        )
    return result


def _normalize_todos(raw_todos: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_todos, list):
        return []
    status_map = {
        "inprogress": "in_progress",
        "in_progress": "in_progress",
        "completed": "completed",
        "done": "completed",
        "pending": "pending",
        "not_started": "pending",
    }
    result: List[Dict[str, Any]] = []
    for item in raw_todos:
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or item.get("step") or item.get("title") or "").strip()
        if not content:
            continue
        raw_status = str(item.get("status") or "pending").strip().lower()
        norm_status = status_map.get(raw_status, "pending")
        active_form = str(item.get("activeForm") or item.get("active_form") or "").strip()
        result.append(
            {
                "content": content,
                "status": norm_status,
                "active_form": active_form,
            }
        )
    return result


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
    if tool_name.startswith("mcp__"):
        parts = tool_name.split("__", 2)
        if len(parts) == 3 and parts[1]:
            meta["server"] = parts[1]
            meta["mcp_tool"] = parts[2]
    rel_file = _extract_tool_file_path(tool_input, cwd)
    if rel_file:
        meta["file_path"] = rel_file
    diff_stats = _compute_edit_diff_stats(tool_name, tool_input, cwd)
    if diff_stats:
        meta.update(diff_stats)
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


def _read_matching_json(
    stream: Any,
    deadline: float,
    matcher: Callable[[Dict[str, Any]], bool],
    buf: Optional[bytearray] = None,
) -> Optional[Dict[str, Any]]:
    if buf is None:
        buf = bytearray()
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        return None
    while True:
        while True:
            nl = buf.find(b"\n")
            if nl == -1:
                break
            raw_line = bytes(buf[:nl])
            del buf[: nl + 1]
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if isinstance(obj, dict) and matcher(obj):
                return obj
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            ready, _, _ = select.select([fd], [], [], min(remaining, 0.25))
        except (OSError, ValueError):
            return None
        if not ready:
            continue
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            return None
        if not chunk:
            stripped = bytes(buf).strip()
            buf.clear()
            if stripped:
                try:
                    obj = json.loads(stripped.decode("utf-8", errors="replace"))
                except ValueError:
                    return None
                if isinstance(obj, dict) and matcher(obj):
                    return obj
            return None
        buf.extend(chunk)


class _AppServerUnavailableError(Exception):
    pass


class _AppServerRpcError(_AppServerUnavailableError):
    pass


def _run_codex_app_server_rpc(
    codex_bin: str,
    method: str,
    params: Dict[str, Any],
    *,
    cwd: Optional[str] = None,
    env_overrides: Optional[Dict[str, str]] = None,
    timeout: float = 3.0,
) -> Dict[str, Any]:
    proc: Optional[subprocess.Popen[bytes]] = None
    try:
        try:
            proc = subprocess.Popen(
                [codex_bin, "app-server"],
                cwd=cwd,
                env=_build_agent_env(env_overrides),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=False,
                bufsize=0,
                start_new_session=True,
            )
        except OSError as exc:
            raise _AppServerUnavailableError(f"Failed launching codex app-server: {exc}") from exc
        assert proc.stdin is not None and proc.stdout is not None
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "orca_web", "title": "Orca Web", "version": __version__},
                "capabilities": {"experimentalApi": True},
            },
        }
        proc.stdin.write((json.dumps(init_req) + "\n").encode("utf-8"))
        proc.stdin.flush()
        deadline = time.monotonic() + timeout
        stdout_buf = bytearray()
        init_resp = _read_matching_json(
            proc.stdout,
            deadline,
            lambda o: o.get("id") == 1,
            buf=stdout_buf,
        )
        if init_resp is None or "result" not in init_resp:
            raise _AppServerUnavailableError("Codex app-server initialize failed")
        proc.stdin.write(
            (json.dumps({"jsonrpc": "2.0", "method": "initialized", "params": {}}) + "\n").encode("utf-8")
        )
        proc.stdin.write(
            (json.dumps({"jsonrpc": "2.0", "id": 2, "method": method, "params": params}) + "\n").encode("utf-8")
        )
        proc.stdin.flush()
        resp = _read_matching_json(
            proc.stdout,
            deadline,
            lambda o: o.get("id") == 2,
            buf=stdout_buf,
        )
        if resp is None:
            raise _AppServerUnavailableError(f"Codex app-server timed out during {method}")
        if "error" in resp:
            err = resp["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise _AppServerRpcError(str(msg))
        res = resp.get("result")
        return res if isinstance(res, dict) else {}
    except (_AppServerUnavailableError, _AppServerRpcError):
        raise
    except (OSError, ValueError) as exc:
        raise _AppServerUnavailableError(str(exc)) from exc
    finally:
        if proc is not None:
            _kill_process_group(proc, timeout=0.5)
            _close_proc_pipes(proc)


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

    def resolve_approval(
        self,
        request_id: str,
        decision: str,
        message: str = "",
        answers: Optional[Dict[str, Any]] = None,
    ) -> None:
        raise ValidationError("No active approval handler for this adapter")

    def interrupt(self) -> None:
        pass

    def stop(self) -> Optional[int]:
        return None
