from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import uuid

from .models import (
    AgentType,
    ChatMessage,
    ConflictError,
    NotFoundError,
    PendingApproval,
    PermissionMode,
    SessionMode,
    SessionRecord,
    SessionStatus,
    ValidationError,
    Worktree,
    redact_env_overrides,
    resolve_binary,
    utc_now_iso,
)
from .store import Store
from .websocket import WebSocketConnection

StatusCallback = Callable[[str, str, SessionStatus, Optional[int]], None]
SessionUpdatedCallback = Callable[[Dict[str, Any]], None]

_STRIPPED_ENV_KEYS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "TMUX", "TMUX_PANE")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_LEADING_MENTION_RE = re.compile(r"^(?:@\S+\s+)+")
_VALID_PERMISSION_MODES = {m.value for m in PermissionMode}
_CHAT_AGENT_TYPES = {AgentType.CLAUDE.value, AgentType.CODEX.value}

_CAPABILITY_CACHE_LOCK = threading.Lock()
_CAPABILITY_CACHE_PATH: Optional[str] = None
_CAPABILITY_CACHE_VAL: Optional[Dict[str, Any]] = None


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def _run_probe(argv: List[str], timeout: float = 2.0) -> Tuple[int, str]:
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return -1, ""
    output = (proc.stdout or proc.stderr or "").strip()
    first_line = output.splitlines()[0].strip() if output else ""
    return proc.returncode, first_line


def probe_cli_capabilities(force_refresh: bool = False) -> Dict[str, Any]:
    global _CAPABILITY_CACHE_PATH, _CAPABILITY_CACHE_VAL
    current_path = os.environ.get("PATH", "")
    with _CAPABILITY_CACHE_LOCK:
        if (
            not force_refresh
            and _CAPABILITY_CACHE_VAL is not None
            and _CAPABILITY_CACHE_PATH == current_path
        ):
            return json.loads(json.dumps(_CAPABILITY_CACHE_VAL))

    claude_bin = resolve_binary("claude")
    claude_info: Dict[str, Any] = {
        "available": False,
        "version": "",
        "stream_json": False,
    }
    if claude_bin:
        code, version = _run_probe([claude_bin, "--version"])
        claude_info = {
            "available": True,
            "version": version,
            "stream_json": code == 0,
        }

    codex_bin = resolve_binary("codex")
    codex_info: Dict[str, Any] = {
        "available": False,
        "version": "",
        "app_server": False,
    }
    if codex_bin:
        _, version = _run_probe([codex_bin, "--version"])
        help_code, _ = _run_probe([codex_bin, "app-server", "--help"])
        codex_info = {
            "available": True,
            "version": version,
            "app_server": help_code == 0,
        }

    result = {"claude": claude_info, "codex": codex_info}
    with _CAPABILITY_CACHE_LOCK:
        _CAPABILITY_CACHE_PATH = current_path
        _CAPABILITY_CACHE_VAL = result
    return json.loads(json.dumps(result))


_TOML_MODEL_RE = re.compile(r'^\s*model\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)
_MODEL_CATALOG_CACHE_LOCK = threading.Lock()
_MODEL_CATALOG_CACHE_KEY: Optional[Tuple[str, str, str]] = None
_MODEL_CATALOG_CACHE_VAL: Optional[Dict[str, List[Dict[str, Any]]]] = None
_VALID_EFFORT_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")


def _readline_with_deadline(stream: Any, deadline: float) -> str:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return ""
    try:
        ready, _, _ = select.select([stream], [], [], min(remaining, 0.25))
    except (OSError, ValueError):
        return ""
    if not ready:
        return "\n"
    try:
        return stream.readline()
    except (OSError, ValueError):
        return ""


def _probe_claude_models(claude_bin: Optional[str]) -> List[Dict[str, Any]]:
    if not claude_bin:
        return []
    proc = None
    try:
        proc = subprocess.Popen(
            [
                claude_bin,
                "-p",
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--verbose",
            ],
            env=_build_agent_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        assert proc.stdin is not None and proc.stdout is not None
        req = {
            "type": "control_request",
            "request_id": "orca_models_init",
            "request": {"subtype": "initialize"},
        }
        proc.stdin.write(json.dumps(req) + "\n")
        proc.stdin.flush()
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            line = _readline_with_deadline(proc.stdout, deadline)
            if not line:
                break
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict) or obj.get("type") != "control_response":
                continue
            resp = obj.get("response")
            if not isinstance(resp, dict) or resp.get("request_id") != "orca_models_init":
                continue
            inner = resp.get("response")
            raw_models = inner.get("models") if isinstance(inner, dict) else None
            if not isinstance(raw_models, list):
                return []
            items: List[Dict[str, Any]] = []
            for entry in raw_models:
                if not isinstance(entry, dict):
                    continue
                val = str(entry.get("value") or "").strip()
                if not val or val == "default":
                    continue
                efforts_raw = entry.get("supportedEffortLevels")
                efforts = (
                    [str(e).strip() for e in efforts_raw if isinstance(e, str) and e.strip()]
                    if isinstance(efforts_raw, list)
                    else []
                )
                items.append(
                    {
                        "id": val,
                        "display_name": str(entry.get("displayName") or val),
                        "resolved_model": str(entry.get("resolvedModel") or ""),
                        "description": str(entry.get("description") or ""),
                        "supported_efforts": efforts,
                        "default_effort": "",
                        "is_default": False,
                    }
                )
            return items
    except (OSError, ValueError):
        return []
    finally:
        if proc is not None:
            _kill_process_group(proc, timeout=0.5)
            _close_proc_pipes(proc)
    return []


def _parse_codex_model_entries(raw_entries: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_entries, list):
        return []
    items: List[Dict[str, Any]] = []
    for entry in raw_entries:
        if not isinstance(entry, dict) or entry.get("hidden"):
            continue
        mid = str(entry.get("id") or entry.get("model") or entry.get("slug") or "").strip()
        if not mid:
            continue
        efforts: List[str] = []
        raw_efforts = entry.get("supportedReasoningEfforts") or entry.get("supported_reasoning_levels")
        if isinstance(raw_efforts, list):
            for eff in raw_efforts:
                if isinstance(eff, str) and eff.strip():
                    efforts.append(eff.strip())
                elif isinstance(eff, dict):
                    val = str(eff.get("reasoningEffort") or eff.get("effort") or "").strip()
                    if val:
                        efforts.append(val)
        items.append(
            {
                "id": mid,
                "display_name": str(entry.get("displayName") or entry.get("display_name") or mid),
                "resolved_model": str(entry.get("model") or mid),
                "description": str(entry.get("description") or ""),
                "supported_efforts": efforts,
                "default_effort": str(
                    entry.get("defaultReasoningEffort") or entry.get("default_reasoning_level") or ""
                ),
                "is_default": bool(entry.get("isDefault")),
            }
        )
    return items


def _probe_codex_models(codex_bin: Optional[str]) -> List[Dict[str, Any]]:
    if codex_bin:
        proc = None
        try:
            proc = subprocess.Popen(
                [codex_bin, "app-server"],
                env=_build_agent_env(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "clientInfo": {
                                "name": "orca_web",
                                "title": "Orca Web",
                                "version": "0.2.0",
                            },
                            "capabilities": {"experimentalApi": True},
                        },
                    }
                )
                + "\n"
            )
            proc.stdin.flush()
            deadline = time.monotonic() + 2.5
            initialized = False
            while time.monotonic() < deadline:
                line = _readline_with_deadline(proc.stdout, deadline)
                if not line:
                    break
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict) and obj.get("id") == 1 and "result" in obj:
                    initialized = True
                    break
            if initialized:
                proc.stdin.write(
                    json.dumps({"jsonrpc": "2.0", "method": "initialized", "params": {}}) + "\n"
                )
                proc.stdin.write(
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "model/list", "params": {}}) + "\n"
                )
                proc.stdin.flush()
                while time.monotonic() < deadline:
                    line = _readline_with_deadline(proc.stdout, deadline)
                    if not line:
                        break
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(obj, dict) and obj.get("id") == 2:
                        res = obj.get("result")
                        data = res.get("data") if isinstance(res, dict) else None
                        parsed = _parse_codex_model_entries(data)
                        if parsed:
                            return parsed
                        break
        except (OSError, ValueError):
            pass
        finally:
            if proc is not None:
                _kill_process_group(proc, timeout=0.5)
                _close_proc_pipes(proc)

    cache_file = Path.home() / ".codex" / "models_cache.json"
    if cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(cached, dict):
                return _parse_codex_model_entries(cached.get("models") or cached.get("data"))
        except (OSError, ValueError):
            pass
    return []


def _merge_model_item(
    target: List[Dict[str, Any]],
    seen: Set[str],
    item: Dict[str, Any],
) -> None:
    mid = str(item.get("id") or "").strip()
    if not mid or mid in seen:
        return
    seen.add(mid)
    target.append(item)


def _merge_model_id(target: List[Dict[str, Any]], seen: Set[str], value: Any) -> None:
    if not isinstance(value, str):
        return
    clean = value.strip()
    if not clean or clean in seen:
        return
    seen.add(clean)
    target.append(
        {
            "id": clean,
            "display_name": clean,
            "resolved_model": "",
            "description": "",
            "supported_efforts": [],
            "default_effort": "",
            "is_default": False,
        }
    )


def discover_available_models(
    store: Optional[Store] = None,
    force_refresh: bool = False,
) -> Dict[str, List[Dict[str, Any]]]:
    global _MODEL_CATALOG_CACHE_KEY, _MODEL_CATALOG_CACHE_VAL
    claude_bin = resolve_binary("claude")
    codex_bin = resolve_binary("codex")
    cache_key = (os.environ.get("PATH", ""), claude_bin or "", codex_bin or "")
    probed: Optional[Dict[str, List[Dict[str, Any]]]] = None
    with _MODEL_CATALOG_CACHE_LOCK:
        if not force_refresh and _MODEL_CATALOG_CACHE_VAL is not None and _MODEL_CATALOG_CACHE_KEY == cache_key:
            probed = json.loads(json.dumps(_MODEL_CATALOG_CACHE_VAL))

    if probed is None:
        probed = {
            AgentType.CLAUDE.value: _probe_claude_models(claude_bin),
            AgentType.CODEX.value: _probe_codex_models(codex_bin),
        }
        with _MODEL_CATALOG_CACHE_LOCK:
            _MODEL_CATALOG_CACHE_KEY = cache_key
            _MODEL_CATALOG_CACHE_VAL = json.loads(json.dumps(probed))

    home = Path.home()
    claude_models: List[Dict[str, Any]] = []
    claude_seen: Set[str] = set()
    for item in probed.get(AgentType.CLAUDE.value, []):
        _merge_model_item(claude_models, claude_seen, item)
    for env_key in (
        "ANTHROPIC_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    ):
        _merge_model_id(claude_models, claude_seen, os.environ.get(env_key, ""))
    claude_settings = home / ".claude" / "settings.json"
    if claude_settings.is_file():
        try:
            data = json.loads(claude_settings.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _merge_model_id(claude_models, claude_seen, data.get("model"))
                env_obj = data.get("env")
                if isinstance(env_obj, dict):
                    for k, v in env_obj.items():
                        if isinstance(k, str) and "MODEL" in k.upper():
                            _merge_model_id(claude_models, claude_seen, v)
        except (OSError, ValueError):
            pass

    codex_models: List[Dict[str, Any]] = []
    codex_seen: Set[str] = set()
    for item in probed.get(AgentType.CODEX.value, []):
        _merge_model_item(codex_models, codex_seen, item)
    for env_key in ("OPENAI_MODEL", "CODEX_MODEL"):
        _merge_model_id(codex_models, codex_seen, os.environ.get(env_key, ""))
    codex_config = home / ".codex" / "config.toml"
    if codex_config.is_file():
        try:
            text = codex_config.read_text(encoding="utf-8", errors="replace")
            for match in _TOML_MODEL_RE.finditer(text):
                _merge_model_id(codex_models, codex_seen, match.group(1))
        except OSError:
            pass

    if store is not None:
        try:
            for rec in store.list_sessions():
                if rec.agent_type == AgentType.CLAUDE.value:
                    _merge_model_id(claude_models, claude_seen, rec.model)
                elif rec.agent_type == AgentType.CODEX.value:
                    _merge_model_id(codex_models, codex_seen, rec.model)
        except Exception:
            pass

    return {
        AgentType.CLAUDE.value: claude_models,
        AgentType.CODEX.value: codex_models,
    }


def derive_session_title(text: str) -> str:
    raw = text.strip()
    if not raw:
        return "New Chat"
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


def _summarize_tool_call(tool_name: str, tool_input: Dict[str, Any], cwd: str = "") -> str:
    lower = tool_name.lower()
    if lower in ("read", "view", "read_file"):
        raw_target = tool_input.get("file_path") or tool_input.get("path") or ""
        target = _display_tool_path(raw_target, cwd)
        return f"Read {target}".strip()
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


def _close_proc_pipes(proc: subprocess.Popen[Any]) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


class _AppServerUnavailableError(Exception):
    pass


class _AppServerRpcError(_AppServerUnavailableError):
    pass


class _BaseChatAdapter:
    def is_alive(self) -> bool:
        return False

    def start(self) -> None:
        raise NotImplementedError

    def send_user_message(self, text: str) -> None:
        raise NotImplementedError

    def resolve_approval(self, request_id: str, decision: str, message: str = "") -> None:
        raise ValidationError("No active approval handler for this adapter")

    def interrupt(self) -> None:
        pass

    def stop(self) -> Optional[int]:
        return None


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
        self._stream_blocks: Dict[int, Dict[str, Any]] = {}
        self._turn_streamed: Dict[str, List[str]] = {"text": [], "thinking": []}
        self._tool_use_map: Dict[str, str] = {}
        self._approval_inputs: Dict[str, Dict[str, Any]] = {}

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None and not self._stop_event.is_set()

    def _build_argv(self) -> List[str]:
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
        if rec.provider_session_id:
            argv.extend(["--resume", rec.provider_session_id])
        return argv

    def start(self) -> None:
        if self.is_alive():
            return
        self._stop_event.clear()
        argv = self._build_argv()
        child_env = _build_agent_env(self._env_overrides)
        try:
            self._proc = subprocess.Popen(
                argv,
                cwd=self._session.record.cwd,
                env=child_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=1,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
        except OSError as exc:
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

    def send_user_message(self, text: str) -> None:
        if not self.is_alive():
            self.start()
        self._write_line(
            {
                "type": "user",
                "message": {"role": "user", "content": text},
            }
        )

    def resolve_approval(self, request_id: str, decision: str, message: str = "") -> None:
        with self._state_lock:
            orig_input = self._approval_inputs.pop(request_id, {})
        if decision in ("allow", "allow_session"):
            resp_payload: Dict[str, Any] = {
                "behavior": "allow",
                "updatedInput": orig_input,
            }
        else:
            resp_payload = {
                "behavior": "deny",
                "message": message or "Denied by user",
            }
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
        with self._write_lock:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
        code = _kill_process_group(proc, timeout=1.0)
        if self._reader_thread is not None and threading.current_thread() is not self._reader_thread:
            self._reader_thread.join(timeout=2.0)
        if self._stderr_thread is not None and threading.current_thread() is not self._stderr_thread:
            self._stderr_thread.join(timeout=1.0)
        _close_proc_pipes(proc)
        self._proc = None
        return code

    def _read_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                stripped = line.rstrip("\r\n")
                if stripped:
                    with self._state_lock:
                        self._stderr_tail.append(stripped)
                        if len(self._stderr_tail) > 20:
                            del self._stderr_tail[:-20]
        except OSError:
            pass

    def _finalize_open_streams(self) -> None:
        with self._state_lock:
            open_blocks = list(self._stream_blocks.values())
            self._stream_blocks.clear()
        for blk in open_blocks:
            self._session.update_message(blk["msg_id"], content=blk["content"], status="done")

    def _handle_stream_event(self, obj: Dict[str, Any]) -> None:
        inner = obj.get("event")
        if not isinstance(inner, dict):
            return
        etype = inner.get("type")
        idx = int(inner.get("index", 0)) if isinstance(inner.get("index"), int) else 0

        if etype == "content_block_start":
            cb = inner.get("content_block")
            if not isinstance(cb, dict):
                return
            cb_type = cb.get("type")
            if cb_type in ("text", "thinking"):
                initial = str(cb.get("text" if cb_type == "text" else "thinking") or "")
                msg = self._session.append_message(
                    role="assistant",
                    kind=cb_type,
                    content=initial,
                    status="streaming",
                )
                with self._state_lock:
                    self._stream_blocks[idx] = {
                        "msg_id": msg.id,
                        "kind": cb_type,
                        "content": initial,
                    }
                    self._turn_streamed[cb_type].append(msg.id)
        elif etype == "content_block_delta":
            delta = inner.get("delta")
            if not isinstance(delta, dict):
                return
            dtype = delta.get("type")
            if dtype == "text_delta":
                kind = "text"
                chunk = str(delta.get("text") or "")
            elif dtype == "thinking_delta":
                kind = "thinking"
                chunk = str(delta.get("thinking") or "")
            else:
                return
            if not chunk:
                return
            with self._state_lock:
                blk = self._stream_blocks.get(idx)
            if blk is None:
                msg = self._session.append_message(
                    role="assistant",
                    kind=kind,
                    content="",
                    status="streaming",
                )
                blk = {"msg_id": msg.id, "kind": kind, "content": ""}
                with self._state_lock:
                    self._stream_blocks[idx] = blk
                    self._turn_streamed[kind].append(msg.id)
            blk["content"] += chunk
            self._session.emit_message_delta(blk["msg_id"], "content", chunk, blk["content"])
        elif etype == "content_block_stop":
            with self._state_lock:
                blk = self._stream_blocks.pop(idx, None)
            if blk is not None:
                self._session.update_message(blk["msg_id"], content=blk["content"], status="done")

    def _handle_assistant(self, obj: Dict[str, Any]) -> None:
        message = obj.get("message")
        if not isinstance(message, dict):
            return
        blocks = message.get("content")
        if not isinstance(blocks, list):
            return

        self._finalize_open_streams()
        with self._state_lock:
            streamed_text = list(self._turn_streamed["text"])
            streamed_thinking = list(self._turn_streamed["thinking"])
            self._turn_streamed = {"text": [], "thinking": []}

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
                    self._session.update_message(msg_id, content=text_val, status="done")
                elif text_val:
                    self._session.append_message(
                        role="assistant",
                        kind="thinking",
                        content=text_val,
                        status="done",
                    )
            elif btype == "text":
                text_val = str(block.get("text") or "")
                if text_idx < len(streamed_text):
                    msg_id = streamed_text[text_idx]
                    text_idx += 1
                    self._session.update_message(msg_id, content=text_val, status="done")
                elif text_val:
                    self._session.append_message(
                        role="assistant",
                        kind="text",
                        content=text_val,
                        status="done",
                    )
            elif btype == "tool_use":
                tool_id = str(block.get("id") or _new_id())
                tool_name = str(block.get("name") or "tool")
                tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                cwd = self._session.record.cwd
                summary = _summarize_tool_call(tool_name, tool_input, cwd=cwd)
                meta: Dict[str, Any] = {
                    "tool_use_id": tool_id,
                    "tool_name": tool_name,
                    "input": tool_input,
                    "summary": summary,
                }
                rel_file = _extract_tool_file_path(tool_input, cwd)
                if rel_file:
                    meta["file_path"] = rel_file
                with self._state_lock:
                    existing_msg_id = self._tool_use_map.get(tool_id)
                if existing_msg_id:
                    self._session.update_message(
                        existing_msg_id,
                        content=summary,
                        metadata=meta,
                        status="running",
                    )
                else:
                    msg = self._session.append_message(
                        role="assistant",
                        kind="tool_use",
                        content=summary,
                        metadata=meta,
                        status="running",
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
                    target_msg_id,
                    metadata=meta,
                    status="error" if is_error else "done",
                )
            else:
                self._session.append_message(
                    role="tool",
                    kind="tool_result",
                    content=output_text,
                    metadata={"tool_use_id": tool_use_id, "is_error": is_error},
                    status="error" if is_error else "done",
                )

    def _handle_control_request(self, obj: Dict[str, Any]) -> None:
        request_id = str(obj.get("request_id") or _new_id())
        req = obj.get("request")
        if not isinstance(req, dict):
            return
        subtype = str(req.get("subtype") or "")
        if subtype != "can_use_tool":
            return
        tool_name = str(req.get("tool_name") or req.get("toolName") or "tool")
        tool_input = req.get("input") if isinstance(req.get("input"), dict) else {}
        with self._state_lock:
            self._approval_inputs[request_id] = tool_input
        approval = PendingApproval(
            request_id=request_id,
            session_id=self._session.record.id,
            tool_name=tool_name,
            title=f"Approve {tool_name}",
            summary=_summarize_tool_call(tool_name, tool_input),
            input=tool_input,
            status="pending",
            created_at=utc_now_iso(),
        )
        self._session.register_approval(approval)

    def _handle_result(self, obj: Dict[str, Any]) -> None:
        self._finalize_open_streams()
        with self._state_lock:
            self._turn_streamed = {"text": [], "thinking": []}
        sid = obj.get("session_id")
        if isinstance(sid, str) and sid:
            self._session.update_provider_metadata(provider_session_id=sid)
        is_error = bool(obj.get("is_error", False))
        result_text = obj.get("result")
        if is_error and isinstance(result_text, str) and result_text.strip():
            err_clean = result_text.strip()
            existing = self._session._store.list_chat_messages(self._session.record.id)
            if not existing or existing[-1].content.strip() != err_clean:
                self._session.append_message(
                    role="assistant",
                    kind="error",
                    content=err_clean,
                    status="error",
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
                    model=model if isinstance(model, str) else None,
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
            for line in proc.stdout:
                if self._stop_event.is_set():
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    self._handle_event(obj)
        except OSError:
            pass
        finally:
            self._finalize_open_streams()
            exit_code = _kill_process_group(proc, timeout=0.5) if self._stop_event.is_set() else proc.wait()
            if not self._stop_event.is_set():
                if self._stderr_thread is not None:
                    self._stderr_thread.join(timeout=1.0)
                _close_proc_pipes(proc)
                with self._state_lock:
                    err_lines = list(self._stderr_tail[-5:])
                self._session.on_adapter_exit(self, exit_code, "\n".join(err_lines))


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
        self._item_msgs: Dict[str, Dict[str, Any]] = {}
        self._approval_rpc_ids: Dict[str, Any] = {}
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
            self._write_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": method,
                    "params": params,
                }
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

    def start(self) -> None:
        if self.is_alive():
            return
        codex_bin = resolve_binary("codex")
        if not codex_bin:
            raise ValidationError("Executable not found on PATH: codex")

        self._stop_event.clear()
        self._handshake_done = False
        child_env = _build_agent_env(self._env_overrides)
        try:
            self._proc = subprocess.Popen(
                [codex_bin, "app-server"],
                cwd=self._session.record.cwd,
                env=child_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=1,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
        except OSError as exc:
            raise _AppServerUnavailableError(f"Failed launching codex app-server: {exc}") from exc

        self._reader_thread = threading.Thread(
            target=self._read_stdout,
            name=f"orca-codex-out-{self._session.record.id}",
            daemon=True,
        )
        self._stderr_thread = threading.Thread(
            target=self._read_stderr,
            name=f"orca-codex-err-{self._session.record.id}",
            daemon=True,
        )
        self._reader_thread.start()
        self._stderr_thread.start()

        try:
            self._rpc_call(
                "initialize",
                {
                    "clientInfo": {
                        "name": "orca_web",
                        "title": "Orca Web",
                        "version": "0.2.0",
                    },
                    "capabilities": {"experimentalApi": True},
                },
                timeout=6.0,
            )
            self._write_json({"jsonrpc": "2.0", "method": "initialized", "params": {}})

            rec = self._session.record
            approval_policy, sandbox = self._permission_policy()
            thread_res: Optional[Dict[str, Any]] = None
            if rec.provider_session_id:
                resume_params: Dict[str, Any] = {
                    "threadId": rec.provider_session_id,
                    "cwd": rec.cwd,
                    "approvalPolicy": approval_policy,
                    "sandbox": sandbox,
                }
                if rec.model:
                    resume_params["model"] = rec.model
                try:
                    thread_res = self._rpc_call("thread/resume", resume_params, timeout=8.0)
                except _AppServerUnavailableError:
                    if self._proc is None or self._proc.poll() is not None:
                        raise
                    thread_res = None

            if thread_res is None:
                start_params: Dict[str, Any] = {
                    "cwd": rec.cwd,
                    "approvalPolicy": approval_policy,
                    "sandbox": sandbox,
                }
                if rec.model:
                    start_params["model"] = rec.model
                thread_res = self._rpc_call("thread/start", start_params, timeout=8.0)

            thread_obj = thread_res.get("thread") if isinstance(thread_res.get("thread"), dict) else {}
            thread_id = str(
                thread_obj.get("id")
                or thread_res.get("threadId")
                or thread_res.get("id")
                or rec.provider_session_id
                or ""
            )
            model = str(thread_obj.get("model") or thread_res.get("model") or "")
            self._thread_id = thread_id
            if thread_id or model:
                self._session.update_provider_metadata(
                    provider_session_id=thread_id or None,
                    model=model or None,
                )
            self._handshake_done = True
        except Exception:
            self.stop()
            raise

    def send_user_message(self, text: str) -> None:
        if not self.is_alive():
            self.start()
        approval_policy, sandbox = self._permission_policy()
        params: Dict[str, Any] = {
            "threadId": self._thread_id,
            "input": [{"type": "text", "text": text}],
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

    def resolve_approval(self, request_id: str, decision: str, message: str = "") -> None:
        with self._state_lock:
            rpc_id = self._approval_rpc_ids.pop(request_id, None)
        if rpc_id is None:
            raise NotFoundError(f"Approval request not found: {request_id}")
        decision_map = {
            "allow": "accept",
            "allow_session": "acceptForSession",
            "deny": "decline",
            "cancel": "cancel",
        }
        mapped = decision_map.get(decision, "decline")
        try:
            self._write_json(
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {"decision": mapped},
                }
            )
        except _AppServerUnavailableError as exc:
            raise ValidationError(str(exc)) from exc

    def interrupt(self) -> None:
        with self._state_lock:
            thread_id = self._thread_id
            turn_id = self._turn_id
        if not turn_id:
            return
        if thread_id and self.is_alive():
            try:
                self._rpc_call(
                    "turn/interrupt",
                    {"threadId": thread_id, "turnId": turn_id},
                    timeout=3.0,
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
        proc = self._proc
        if proc is None:
            return None
        with self._write_lock:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
        code = _kill_process_group(proc, timeout=1.0)
        if self._reader_thread is not None and threading.current_thread() is not self._reader_thread:
            self._reader_thread.join(timeout=2.0)
        if self._stderr_thread is not None and threading.current_thread() is not self._stderr_thread:
            self._stderr_thread.join(timeout=1.0)
        _close_proc_pipes(proc)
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
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                stripped = line.rstrip("\r\n")
                if stripped:
                    with self._state_lock:
                        self._stderr_tail.append(stripped)
                        if len(self._stderr_tail) > 20:
                            del self._stderr_tail[:-20]
        except OSError:
            pass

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
            role="assistant",
            kind=kind,
            content=initial_content,
            metadata=metadata,
            status=status,
        )
        entry = {
            "msg_id": msg.id,
            "kind": kind,
            "content": initial_content,
            "metadata": dict(metadata or {}),
        }
        with self._state_lock:
            self._item_msgs[item_id] = entry
        return entry

    def _summarize_codex_item(self, item: Dict[str, Any]) -> Tuple[str, str, Dict[str, Any]]:
        itype = str(item.get("type") or "")
        if itype == "commandExecution":
            cmd = item.get("command") or ""
            summary = _summarize_tool_call("commandExecution", {"command": cmd})
            meta: Dict[str, Any] = {
                "tool_name": "commandExecution",
                "input": {"command": cmd},
                "summary": summary,
            }
            if "aggregatedOutput" in item and isinstance(item["aggregatedOutput"], str):
                meta["output"] = item["aggregatedOutput"]
            elif "output" in item and isinstance(item["output"], str):
                meta["output"] = item["output"]
            if "exitCode" in item:
                meta["exit_code"] = item["exitCode"]
            return "tool_use", summary, meta
        if itype == "fileChange":
            changes = item.get("changes") if isinstance(item.get("changes"), list) else []
            cwd = self._session.record.cwd
            summary = _summarize_tool_call("fileChange", {"changes": changes}, cwd=cwd)
            meta = {
                "tool_name": "fileChange",
                "input": {"changes": changes},
                "summary": summary,
            }
            rel_file = _extract_tool_file_path({"changes": changes}, cwd)
            if rel_file:
                meta["file_path"] = rel_file
            if isinstance(item.get("output"), str):
                meta["output"] = item["output"]
            return "tool_use", summary, meta
        if itype == "mcpToolCall":
            tool_name = str(item.get("tool") or item.get("name") or "mcpToolCall")
            args = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
            summary = _summarize_tool_call(tool_name, args)
            meta = {
                "tool_name": tool_name,
                "server": item.get("server", ""),
                "input": args,
                "summary": summary,
            }
            if "result" in item:
                meta["output"] = (
                    item["result"]
                    if isinstance(item["result"], str)
                    else json.dumps(item["result"], separators=(",", ":"))
                )
            return "tool_use", summary, meta
        if itype == "reasoning":
            text = _extract_text_blocks(item.get("summary") or item.get("text") or item.get("content"))
            return "thinking", text, {}
        text = _extract_text_blocks(item.get("text") or item.get("content"))
        return "text", text, {}

    def _handle_notification(self, method: str, params: Dict[str, Any]) -> None:
        if method == "turn/started":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            tid = turn.get("id") or params.get("turnId")
            if isinstance(tid, str) and tid:
                with self._state_lock:
                    self._turn_id = tid
            self._session.set_status(SessionStatus.RUNNING)
            return

        if method == "thread/name/updated":
            name = params.get("name") or params.get("title")
            if isinstance(name, str) and name.strip() and self._session.record.title_source != "user":
                self._session.update_title(name.strip(), source="auto")
            return

        if method == "item/started":
            item = params.get("item") if isinstance(params.get("item"), dict) else {}
            if item.get("type") == "userMessage":
                return
            item_id = str(item.get("id") or params.get("itemId") or _new_id())
            kind, content, meta = self._summarize_codex_item(item)
            status = "running" if kind == "tool_use" else "streaming"
            self._ensure_item_message(item_id, kind, content, meta, status=status)
            return

        if method == "item/agentMessage/delta":
            item_id = str(params.get("itemId") or params.get("id") or "agent_default")
            delta = str(params.get("delta") or params.get("text") or "")
            if not delta:
                return
            entry = self._ensure_item_message(item_id, "text", "", status="streaming")
            entry["content"] += delta
            self._session.emit_message_delta(entry["msg_id"], "content", delta, entry["content"])
            return

        if method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
            item_id = str(params.get("itemId") or params.get("id") or "reasoning_default")
            delta = str(params.get("delta") or params.get("text") or "")
            if not delta:
                return
            entry = self._ensure_item_message(item_id, "thinking", "", status="streaming")
            entry["content"] += delta
            self._session.emit_message_delta(entry["msg_id"], "content", delta, entry["content"])
            return

        if method in ("item/commandExecution/outputDelta", "item/fileChange/outputDelta"):
            item_id = str(params.get("itemId") or params.get("id") or "")
            delta = str(params.get("delta") or params.get("output") or "")
            if not item_id or not delta:
                return
            entry = self._ensure_item_message(
                item_id,
                "tool_use",
                "Run command" if "command" in method else "Edit files",
                metadata={"tool_name": "commandExecution" if "command" in method else "fileChange"},
                status="running",
            )
            prev_out = str(entry["metadata"].get("output") or "")
            entry["metadata"]["output"] = prev_out + delta
            self._session.update_message(entry["msg_id"], metadata=entry["metadata"], status="running")
            return

        if method == "item/completed":
            item = params.get("item") if isinstance(params.get("item"), dict) else {}
            if item.get("type") == "userMessage":
                return
            item_id = str(item.get("id") or params.get("itemId") or _new_id())
            kind, content, meta = self._summarize_codex_item(item)
            failed = item.get("status") == "failed" or (
                isinstance(item.get("exitCode"), int) and item.get("exitCode") != 0
            )
            final_status = "error" if failed else "done"
            with self._state_lock:
                existing = self._item_msgs.pop(item_id, None)
            if existing is not None:
                merged_meta = dict(existing["metadata"])
                merged_meta.update(meta)
                final_content = content if content else existing["content"]
                self._session.update_message(
                    existing["msg_id"],
                    content=final_content,
                    metadata=merged_meta,
                    status=final_status,
                )
            else:
                self._session.append_message(
                    role="assistant",
                    kind=kind,
                    content=content,
                    metadata=meta,
                    status=final_status,
                )
            return

        if method == "turn/completed":
            with self._state_lock:
                open_items = list(self._item_msgs.values())
                self._item_msgs.clear()
                self._turn_id = None
            for entry in open_items:
                self._session.update_message(
                    entry["msg_id"],
                    content=entry["content"],
                    metadata=entry["metadata"],
                    status="done",
                )
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else params
            t_status = str(turn.get("status") or "completed")
            is_error = t_status in ("failed", "error")
            err_obj = turn.get("error")
            if is_error and err_obj:
                err_msg = str(err_obj.get("message") if isinstance(err_obj, dict) else err_obj).strip()
                existing = self._session._store.list_chat_messages(self._session.record.id)
                if err_msg and (not existing or existing[-1].content.strip() != err_msg):
                    self._session.append_message(
                        role="assistant",
                        kind="error",
                        content=err_msg,
                        status="error",
                    )
            usage = turn.get("usage") if isinstance(turn.get("usage"), dict) else {}
            self._session.append_message(
                role="system",
                kind="turn_summary",
                content="Turn failed" if is_error else "Turn completed",
                metadata={
                    "status": t_status,
                    "usage": usage,
                    "thread_id": self._thread_id,
                    "is_error": is_error,
                },
                status="error" if is_error else "done",
            )
            self._session.clear_pending_approvals()
            self._session.set_status(SessionStatus.IDLE)
            return

        if method == "error":
            if params.get("willRetry"):
                return
            err_msg = (
                params.get("message")
                or (params.get("error", {}).get("message") if isinstance(params.get("error"), dict) else None)
                or json.dumps(params, separators=(",", ":"))
            )
            self._session.append_message(
                role="assistant",
                kind="error",
                content=str(err_msg),
                status="error",
            )

    def _handle_server_request(self, rpc_id: Any, method: str, params: Dict[str, Any]) -> None:
        req_id = f"rpc-{rpc_id}"
        with self._state_lock:
            self._approval_rpc_ids[req_id] = rpc_id

        if "commandExecution" in method:
            tool_name = "commandExecution"
            summary = _summarize_tool_call("commandExecution", params)
            title = "Approve Command"
        elif "fileChange" in method:
            tool_name = "fileChange"
            summary = _summarize_tool_call("fileChange", params)
            title = "Approve File Change"
        else:
            tool_name = method
            summary = str(params.get("reason") or _summarize_tool_call(method, params))
            title = f"Approve {method}"

        approval = PendingApproval(
            request_id=req_id,
            session_id=self._session.record.id,
            tool_name=tool_name,
            title=title,
            summary=summary,
            input=params,
            status="pending",
            created_at=utc_now_iso(),
        )
        self._session.register_approval(approval)

    def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                if self._stop_event.is_set():
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                has_id = "id" in obj and obj["id"] is not None
                has_method = isinstance(obj.get("method"), str)
                if has_id and not has_method:
                    rpc_id = obj["id"]
                    with self._rpc_lock:
                        waiter = self._pending_rpc.get(rpc_id)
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
        except OSError:
            pass
        finally:
            self._wake_pending_rpcs()
            exit_code = _kill_process_group(proc, timeout=0.5) if self._stop_event.is_set() else proc.wait()
            if not self._stop_event.is_set() and self._handshake_done:
                if self._stderr_thread is not None:
                    self._stderr_thread.join(timeout=1.0)
                _close_proc_pipes(proc)
                with self._state_lock:
                    err_lines = list(self._stderr_tail[-5:])
                self._session.on_adapter_exit(self, exit_code, "\n".join(err_lines))


class CodexExecAdapter(_BaseChatAdapter):
    def __init__(
        self,
        session: ChatSession,
        env_overrides: Optional[Dict[str, str]] = None,
    ) -> None:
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

    def _build_argv(self) -> List[str]:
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
        if rec.provider_session_id:
            argv = [codex_bin, "exec", "resume", "--json"]
            if rec.model:
                argv.extend(["--model", rec.model])
            argv.extend(perm_flags)
            argv.extend([rec.provider_session_id, "-"])
            return argv
        argv = [codex_bin, "exec", "--json", "--cd", rec.cwd]
        if rec.model:
            argv.extend(["--model", rec.model])
        argv.extend(perm_flags)
        argv.append("-")
        return argv

    def send_user_message(self, text: str) -> None:
        with self._lock:
            if (self._proc is not None and self._proc.poll() is None) or (
                self._worker is not None and self._worker.is_alive()
            ):
                raise ConflictError("Turn already running")
            argv = self._build_argv()
            worker = threading.Thread(
                target=self._run_turn,
                args=(argv, text),
                name=f"orca-codex-exec-{self._session.record.id}",
                daemon=True,
            )
            self._worker = worker
            worker.start()

    def _run_turn(self, argv: List[str], text: str) -> None:
        child_env = _build_agent_env(self._env_overrides)
        try:
            proc = subprocess.Popen(
                argv,
                cwd=self._session.record.cwd,
                env=child_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=1,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
        except OSError as exc:
            self._session.append_message(
                role="assistant",
                kind="error",
                content=f"Failed to launch codex exec: {exc}",
                status="error",
            )
            self._session.set_status(SessionStatus.IDLE)
            return

        with self._lock:
            self._proc = proc

        stderr_tail: List[str] = []
        stderr_lock = threading.Lock()

        def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            try:
                for err_line in proc.stderr:
                    stripped_err = err_line.rstrip("\r\n")
                    if stripped_err:
                        with stderr_lock:
                            stderr_tail.append(stripped_err[-4000:])
                            if len(stderr_tail) > 20:
                                del stderr_tail[:-20]
            except OSError:
                pass

        stderr_thread = threading.Thread(
            target=_drain_stderr,
            name=f"orca-codex-exec-err-{self._session.record.id}",
            daemon=True,
        )
        stderr_thread.start()

        item_msgs: Dict[str, str] = {}
        turn_completed = False
        try:
            if proc.stdin is not None:
                proc.stdin.write(text)
                proc.stdin.close()
            if proc.stdout is not None:
                for line in proc.stdout:
                    if self._stop_event.is_set():
                        break
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    etype = str(obj.get("type") or "")
                    if etype == "thread.started":
                        tid = obj.get("thread_id") or obj.get("threadId")
                        if isinstance(tid, str) and tid:
                            self._session.update_provider_metadata(provider_session_id=tid)
                    elif etype in ("item.started", "item.updated", "item.completed"):
                        item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
                        item_id = str(item.get("id") or _new_id())
                        raw_type = str(item.get("type") or "")
                        if raw_type in ("user_message", "userMessage"):
                            continue
                        is_done = etype == "item.completed"
                        if raw_type in ("agent_message", "agentMessage"):
                            kind = "text"
                            content = str(item.get("text") or _extract_text_blocks(item.get("content")))
                            meta: Dict[str, Any] = {}
                        elif raw_type == "reasoning":
                            kind = "thinking"
                            content = str(item.get("text") or _extract_text_blocks(item.get("summary")))
                            meta = {}
                        else:
                            kind = "tool_use"
                            cwd = self._session.record.cwd
                            content = _summarize_tool_call(raw_type or "tool", item, cwd=cwd)
                            meta = {
                                "tool_name": raw_type or "tool",
                                "input": item,
                                "summary": content,
                            }
                            rel_file = _extract_tool_file_path(item, cwd)
                            if rel_file:
                                meta["file_path"] = rel_file
                            if isinstance(item.get("aggregated_output"), str):
                                meta["output"] = item["aggregated_output"]
                            elif isinstance(item.get("output"), str):
                                meta["output"] = item["output"]
                        status = "done" if is_done else ("running" if kind == "tool_use" else "streaming")
                        existing_id = item_msgs.get(item_id)
                        if existing_id:
                            self._session.update_message(
                                existing_id,
                                content=content,
                                metadata=meta if meta else None,
                                status=status,
                            )
                        else:
                            msg = self._session.append_message(
                                role="assistant",
                                kind=kind,
                                content=content,
                                metadata=meta,
                                status=status,
                            )
                            item_msgs[item_id] = msg.id
                    elif etype == "turn.completed":
                        turn_completed = True
                        usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
                        self._session.append_message(
                            role="system",
                            kind="turn_summary",
                            content="Turn completed",
                            metadata={"usage": usage, "is_error": False},
                            status="done",
                        )
                    elif etype in ("turn.failed", "error"):
                        turn_completed = True
                        err_val = obj.get("error") or obj.get("message") or "Codex turn failed"
                        err_text = err_val.get("message") if isinstance(err_val, dict) else str(err_val)
                        self._session.append_message(
                            role="assistant",
                            kind="error",
                            content=str(err_text),
                            status="error",
                        )
        except OSError:
            pass
        finally:
            code = _kill_process_group(proc, timeout=0.5) if self._stop_event.is_set() else proc.wait()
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


class ChatSession:
    def __init__(
        self,
        record: SessionRecord,
        store: Store,
        on_status_change: Optional[StatusCallback] = None,
        on_session_updated: Optional[SessionUpdatedCallback] = None,
        env_overrides: Optional[Dict[str, str]] = None,
    ) -> None:
        self.record = record
        self.store = store
        self.status = SessionStatus.IDLE
        self.exit_code: Optional[int] = None
        self._env_overrides = dict(env_overrides or {})
        self._on_status_change = on_status_change
        self._on_session_updated = on_session_updated
        self._lock = threading.Lock()
        self._adapter_lifecycle_lock = threading.Lock()
        self._broadcast_lock = threading.Lock()
        self._subscribers: Set[WebSocketConnection] = set()
        self._pending_approvals: Dict[str, PendingApproval] = {}
        self._adapter: Optional[_BaseChatAdapter] = None
        self._use_codex_exec_fallback = False

    def summary(self) -> Dict[str, Any]:
        with self._lock:
            data = self.record.to_dict()
            data["status"] = self.status.value
            data["exit_code"] = self.exit_code
            data["pid"] = None
            data["pending_approval_count"] = len(self._pending_approvals)
            return data

    def pending_approvals_list(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [a.to_dict() for a in self._pending_approvals.values()]

    def snapshot_payload(self) -> Dict[str, Any]:
        messages = [m.to_dict() for m in self.store.list_chat_messages(self.record.id)]
        return {
            "type": "snapshot",
            "session": self.summary(),
            "messages": messages,
            "pending_approvals": self.pending_approvals_list(),
        }

    def subscribe(self, ws: WebSocketConnection) -> None:
        with self._broadcast_lock:
            payload = self.snapshot_payload()
            with self._lock:
                if self.status != SessionStatus.EXITED:
                    self._subscribers.add(ws)
            ok = ws.send_json(payload)
            if not ok:
                with self._lock:
                    self._subscribers.discard(ws)

    def unsubscribe(self, ws: WebSocketConnection) -> None:
        with self._lock:
            self._subscribers.discard(ws)

    def _broadcast(self, payload: Dict[str, Any]) -> None:
        with self._broadcast_lock:
            with self._lock:
                targets = list(self._subscribers)
            dead: Set[WebSocketConnection] = set()
            for ws in targets:
                if not ws.send_json(payload):
                    dead.add(ws)
            if dead:
                with self._lock:
                    self._subscribers.difference_update(dead)

    def _close_subscribers(self, code: int = 1000) -> None:
        with self._lock:
            targets = list(self._subscribers)
            self._subscribers.clear()
        for ws in targets:
            ws.close(code)

    def set_status(self, new_status: SessionStatus, exit_code: Optional[int] = None) -> None:
        changed = False
        with self._lock:
            if self.status == SessionStatus.EXITED and new_status != SessionStatus.EXITED:
                return
            if self.status != new_status or self.exit_code != exit_code:
                self.status = new_status
                self.exit_code = exit_code
                changed = True
            sid = self.record.id
            wt_id = self.record.worktree_id
        if changed:
            self._broadcast(
                {
                    "type": "status",
                    "status": new_status.value,
                    "exit_code": exit_code,
                }
            )
            if self._on_status_change is not None:
                self._on_status_change(sid, wt_id, new_status, exit_code)

    def update_record_fields(self, **fields: Any) -> SessionRecord:
        updated = self.store.update_session(self.record.id, **fields)
        if updated is None:
            raise NotFoundError(f"Session not found: {self.record.id}")
        with self._lock:
            self.record = updated
        summary = self.summary()
        self._broadcast({"type": "session_updated", "session": summary})
        if self._on_session_updated is not None:
            self._on_session_updated(summary)
        return updated

    def update_title(self, title: str, source: str) -> None:
        self.update_record_fields(title=title, title_source=source)

    def update_provider_metadata(
        self,
        provider_session_id: Optional[str] = None,
        model: Optional[str] = None,
    ) -> None:
        fields: Dict[str, Any] = {}
        with self._lock:
            if provider_session_id and provider_session_id != self.record.provider_session_id:
                fields["provider_session_id"] = provider_session_id
            if model and model != self.record.model:
                fields["model"] = model
        if fields:
            self.update_record_fields(**fields)

    def append_message(
        self,
        role: str,
        kind: str,
        content: str,
        metadata: Optional[Dict[str, Any]] = None,
        status: str = "done",
    ) -> ChatMessage:
        msg = self.store.append_chat_message(
            session_id=self.record.id,
            role=role,
            kind=kind,
            content=content,
            metadata=metadata,
            status=status,
        )
        refreshed = self.store.get_session(self.record.id)
        if refreshed is not None:
            with self._lock:
                self.record = refreshed
        self._broadcast({"type": "message_added", "message": msg.to_dict()})
        return msg

    def emit_message_delta(self, msg_id: str, field: str, delta: str, full_content: str) -> None:
        self.store.update_chat_message(msg_id, content=full_content)
        self._broadcast(
            {
                "type": "message_delta",
                "message_id": msg_id,
                "field": field,
                "delta": delta,
            }
        )

    def update_message(
        self,
        msg_id: str,
        content: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        status: Optional[str] = None,
    ) -> Optional[ChatMessage]:
        updated = self.store.update_chat_message(
            msg_id,
            content=content,
            metadata=metadata,
            status=status,
        )
        if updated is not None:
            self._broadcast({"type": "message_updated", "message": updated.to_dict()})
        return updated

    def register_approval(self, approval: PendingApproval) -> None:
        with self._lock:
            self._pending_approvals[approval.request_id] = approval
        self._broadcast({"type": "approval_request", "approval": approval.to_dict()})
        self.set_status(SessionStatus.NEEDS_INPUT)

    def clear_pending_approvals(self) -> None:
        with self._lock:
            remaining = list(self._pending_approvals.keys())
            self._pending_approvals.clear()
        for req_id in remaining:
            self._broadcast(
                {
                    "type": "approval_resolved",
                    "request_id": req_id,
                    "decision": "expired",
                }
            )

    def _ensure_adapter(self) -> _BaseChatAdapter:
        with self._adapter_lifecycle_lock:
            with self._lock:
                if self.status == SessionStatus.EXITED:
                    raise ConflictError("Chat session has been terminated")
                existing = self._adapter
                agent_type = self.record.agent_type
                use_fallback = self._use_codex_exec_fallback
            if existing is not None and existing.is_alive():
                return existing
            if existing is not None:
                with self._lock:
                    if self._adapter is existing:
                        self._adapter = None
                existing.stop()

            spawned: Optional[_BaseChatAdapter] = None
            if agent_type == AgentType.CLAUDE.value:
                candidate = ClaudeStreamAdapter(self, env_overrides=self._env_overrides)
                candidate.start()
                spawned = candidate
            elif agent_type == AgentType.CODEX.value:
                if not use_fallback:
                    primary = CodexAppServerAdapter(self, env_overrides=self._env_overrides)
                    try:
                        primary.start()
                        spawned = primary
                    except _AppServerUnavailableError:
                        with self._lock:
                            self._use_codex_exec_fallback = True
                if spawned is None:
                    fallback = CodexExecAdapter(self, env_overrides=self._env_overrides)
                    fallback.start()
                    spawned = fallback
            else:
                raise ValidationError(f"Unsupported chat agent_type: {agent_type}")

            with self._lock:
                if self.status == SessionStatus.EXITED:
                    terminated = True
                else:
                    terminated = False
                    self._adapter = spawned
            if terminated:
                spawned.stop()
                raise ConflictError("Chat session has been terminated")
            return spawned

    def send_user_message(self, text: str) -> ChatMessage:
        cleaned = text.strip()
        if not cleaned:
            raise ValidationError("Message text cannot be empty")
        with self._lock:
            if self.status == SessionStatus.EXITED:
                raise ConflictError("Chat session has been terminated")
            needs_auto_title = self.record.title_source == "default"

        if needs_auto_title:
            self.update_title(derive_session_title(cleaned), source="auto")

        user_msg = self.append_message(
            role="user",
            kind="text",
            content=text,
            status="done",
        )
        self.set_status(SessionStatus.RUNNING)
        try:
            adapter = self._ensure_adapter()
            adapter.send_user_message(text)
        except ConflictError:
            raise
        except Exception as exc:
            self.append_message(
                role="assistant",
                kind="error",
                content=str(exc),
                status="error",
            )
            self.set_status(SessionStatus.IDLE)
            raise
        return user_msg

    def resolve_approval(self, request_id: str, decision: str, message: str = "") -> None:
        if decision not in ("allow", "allow_session", "deny"):
            raise ValidationError("decision must be 'allow', 'allow_session', or 'deny'")
        with self._lock:
            approval = self._pending_approvals.get(request_id)
            adapter = self._adapter
        if approval is None:
            raise NotFoundError(f"Pending approval not found: {request_id}")
        if adapter is None:
            raise ValidationError("Chat adapter is not active")

        adapter.resolve_approval(request_id, decision, message=message)
        with self._lock:
            self._pending_approvals.pop(request_id, None)
            still_pending = bool(self._pending_approvals)
        self._broadcast(
            {
                "type": "approval_resolved",
                "request_id": request_id,
                "decision": decision,
            }
        )
        if not still_pending:
            self.set_status(SessionStatus.RUNNING)

    def interrupt(self) -> None:
        with self._lock:
            adapter = self._adapter
        if adapter is not None:
            adapter.interrupt()
        self.clear_pending_approvals()

    def pause_adapter(self) -> None:
        with self._adapter_lifecycle_lock:
            with self._lock:
                adapter = self._adapter
                self._adapter = None
            if adapter is not None:
                adapter.stop()
            self.clear_pending_approvals()
            if self.status != SessionStatus.EXITED:
                self.set_status(SessionStatus.IDLE)

    def on_adapter_exit(
        self,
        adapter: _BaseChatAdapter,
        exit_code: Optional[int],
        stderr_text: str,
    ) -> None:
        with self._lock:
            if self._adapter is not adapter:
                return
            self._adapter = None
            was_running = self.status in (SessionStatus.RUNNING, SessionStatus.NEEDS_INPUT)
        self.clear_pending_approvals()
        if was_running and exit_code not in (None, 0):
            detail = stderr_text.strip() or f"Agent process exited with code {exit_code}"
            self.append_message(
                role="assistant",
                kind="error",
                content=detail,
                status="error",
            )
        if self.status != SessionStatus.EXITED:
            self.set_status(SessionStatus.IDLE, exit_code=exit_code)

    def terminate(self, close_code: int = 1000) -> None:
        with self._adapter_lifecycle_lock:
            with self._lock:
                adapter = self._adapter
                self._adapter = None
            exit_code = adapter.stop() if adapter is not None else None
            self.clear_pending_approvals()
            self.set_status(SessionStatus.EXITED, exit_code=exit_code)
            self._close_subscribers(close_code)


def _iso_from_mtime(path: Path) -> str:
    try:
        ts = path.stat().st_mtime
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    except OSError:
        return utc_now_iso()


def _parse_claude_jsonl_meta(path: Path, target_cwd: str) -> Optional[Dict[str, Any]]:
    matched_cwd: Optional[str] = None
    session_id = path.stem
    first_prompt = ""
    last_ts = ""
    msg_count = 0
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx > 500:
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                cwd = obj.get("cwd")
                if isinstance(cwd, str) and cwd and matched_cwd is None:
                    if os.path.realpath(cwd) != target_cwd:
                        return None
                    matched_cwd = cwd
                sid = obj.get("sessionId") or obj.get("session_id")
                if isinstance(sid, str) and sid:
                    session_id = sid
                ts = obj.get("timestamp")
                if isinstance(ts, str) and ts:
                    last_ts = ts
                rec_type = obj.get("type")
                if rec_type in ("user", "assistant"):
                    msg_count += 1
                    if rec_type == "user" and not first_prompt:
                        msg_obj = obj.get("message")
                        text = _extract_text_blocks(
                            msg_obj.get("content") if isinstance(msg_obj, dict) else obj.get("content")
                        ).strip()
                        if text:
                            first_prompt = text
    except OSError:
        return None
    if matched_cwd is None:
        return None
    return {
        "agent_type": AgentType.CLAUDE.value,
        "provider_session_id": session_id,
        "title": derive_session_title(first_prompt) if first_prompt else f"Claude ({session_id[:8]})",
        "updated_at": last_ts or _iso_from_mtime(path),
        "cwd": matched_cwd,
        "message_count": msg_count,
    }


def _parse_codex_jsonl_meta(path: Path, target_cwd: str) -> Optional[Dict[str, Any]]:
    matched_cwd: Optional[str] = None
    session_id = path.stem
    first_prompt = ""
    last_ts = ""
    msg_count = 0
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx > 500:
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                ts = obj.get("timestamp")
                if isinstance(ts, str) and ts:
                    last_ts = ts
                rec_type = obj.get("type")
                payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                if rec_type == "session_meta":
                    cwd = payload.get("cwd") or obj.get("cwd")
                    if isinstance(cwd, str) and cwd:
                        if os.path.realpath(cwd) != target_cwd:
                            return None
                        matched_cwd = cwd
                    sid = payload.get("id") or obj.get("id")
                    if isinstance(sid, str) and sid:
                        session_id = sid
                elif matched_cwd is None and isinstance(obj.get("cwd"), str):
                    if os.path.realpath(obj["cwd"]) != target_cwd:
                        return None
                    matched_cwd = obj["cwd"]
                    if isinstance(obj.get("id"), str):
                        session_id = obj["id"]
                if rec_type == "event_msg" and payload.get("type") == "user_message":
                    msg_count += 1
                    txt = str(payload.get("message") or payload.get("text") or "").strip()
                    if txt and not first_prompt:
                        first_prompt = txt
                elif rec_type == "response_item":
                    role = payload.get("role")
                    if role in ("user", "assistant"):
                        msg_count += 1
                        if role == "user" and not first_prompt:
                            txt = _extract_text_blocks(payload.get("content")).strip()
                            if txt:
                                first_prompt = txt
    except OSError:
        return None
    if matched_cwd is None:
        return None
    return {
        "agent_type": AgentType.CODEX.value,
        "provider_session_id": session_id,
        "title": derive_session_title(first_prompt) if first_prompt else f"Codex ({session_id[:8]})",
        "updated_at": last_ts or _iso_from_mtime(path),
        "cwd": matched_cwd,
        "message_count": msg_count,
    }


def _collect_recent_jsonl(base_dir: Path, max_files: int = 120) -> List[Path]:
    if not base_dir.is_dir():
        return []
    found: List[Tuple[float, Path]] = []
    for root, _, files in os.walk(base_dir):
        for fname in files:
            if not fname.endswith(".jsonl"):
                continue
            full = Path(root) / fname
            try:
                mtime = full.stat().st_mtime
            except OSError:
                continue
            found.append((mtime, full))
    found.sort(key=lambda item: item[0], reverse=True)
    return [p for _, p in found[:max_files]]


def discover_native_sessions(worktree_path: str, limit: int = 30) -> List[Dict[str, Any]]:
    target_cwd = os.path.realpath(worktree_path)
    home = Path.home()
    results: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str]] = set()

    for path in _collect_recent_jsonl(home / ".claude" / "projects"):
        meta = _parse_claude_jsonl_meta(path, target_cwd)
        if meta is None:
            continue
        key = (meta["agent_type"], meta["provider_session_id"])
        if key not in seen:
            seen.add(key)
            results.append(meta)

    for path in _collect_recent_jsonl(home / ".codex" / "sessions"):
        meta = _parse_codex_jsonl_meta(path, target_cwd)
        if meta is None:
            continue
        key = (meta["agent_type"], meta["provider_session_id"])
        if key not in seen:
            seen.add(key)
            results.append(meta)

    results.sort(key=lambda item: item.get("updated_at", ""), reverse=True)
    return results[: max(1, min(limit, 100))]


def load_native_transcript(
    agent_type: str,
    provider_session_id: str,
    worktree_path: str,
) -> Tuple[str, List[Dict[str, Any]]]:
    if agent_type not in _CHAT_AGENT_TYPES:
        raise ValidationError("agent_type must be 'claude' or 'codex'")
    if (
        not isinstance(provider_session_id, str)
        or not provider_session_id.strip()
        or "/" in provider_session_id
        or "\\" in provider_session_id
        or ".." in provider_session_id
        or "\x00" in provider_session_id
    ):
        raise ValidationError("Invalid provider_session_id")

    target_cwd = os.path.realpath(worktree_path)
    home = Path.home()
    base_dir = (
        home / ".claude" / "projects"
        if agent_type == AgentType.CLAUDE.value
        else home / ".codex" / "sessions"
    )
    parser = (
        _parse_claude_jsonl_meta
        if agent_type == AgentType.CLAUDE.value
        else _parse_codex_jsonl_meta
    )

    matched_path: Optional[Path] = None
    matched_title = ""
    for path in _collect_recent_jsonl(base_dir, max_files=200):
        meta = parser(path, target_cwd)
        if meta is not None and meta["provider_session_id"] == provider_session_id:
            matched_path = path
            matched_title = meta["title"]
            break
    if matched_path is None:
        raise NotFoundError(f"Native {agent_type} session not found for this worktree: {provider_session_id}")

    messages: List[Dict[str, Any]] = []
    try:
        with open(matched_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                ts = str(obj.get("timestamp") or utc_now_iso())
                if agent_type == AgentType.CLAUDE.value:
                    rec_type = obj.get("type")
                    msg_obj = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                    content = msg_obj.get("content", obj.get("content"))
                    if rec_type == "user":
                        text = _extract_text_blocks(content).strip()
                        if text:
                            messages.append(
                                {
                                    "role": "user",
                                    "kind": "text",
                                    "content": text,
                                    "metadata": {},
                                    "created_at": ts,
                                }
                            )
                    elif rec_type == "assistant":
                        if isinstance(content, list):
                            for blk in content:
                                if not isinstance(blk, dict):
                                    continue
                                btype = blk.get("type")
                                if btype == "thinking" and blk.get("thinking"):
                                    messages.append(
                                        {
                                            "role": "assistant",
                                            "kind": "thinking",
                                            "content": str(blk["thinking"]),
                                            "metadata": {},
                                            "created_at": ts,
                                        }
                                    )
                                elif btype == "text" and blk.get("text"):
                                    messages.append(
                                        {
                                            "role": "assistant",
                                            "kind": "text",
                                            "content": str(blk["text"]),
                                            "metadata": {},
                                            "created_at": ts,
                                        }
                                    )
                                elif btype == "tool_use":
                                    tname = str(blk.get("name") or "tool")
                                    tinput = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                                    summary = _summarize_tool_call(tname, tinput, cwd=worktree_path)
                                    tmeta: Dict[str, Any] = {
                                        "tool_name": tname,
                                        "input": tinput,
                                        "summary": summary,
                                    }
                                    rel_file = _extract_tool_file_path(tinput, worktree_path)
                                    if rel_file:
                                        tmeta["file_path"] = rel_file
                                    messages.append(
                                        {
                                            "role": "assistant",
                                            "kind": "tool_use",
                                            "content": summary,
                                            "metadata": tmeta,
                                            "created_at": ts,
                                        }
                                    )
                        else:
                            text = _extract_text_blocks(content).strip()
                            if text:
                                messages.append(
                                    {
                                        "role": "assistant",
                                        "kind": "text",
                                        "content": text,
                                        "metadata": {},
                                        "created_at": ts,
                                    }
                                )
                else:
                    rec_type = obj.get("type")
                    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                    if rec_type == "event_msg" and payload.get("type") == "user_message":
                        text = str(payload.get("message") or payload.get("text") or "").strip()
                        if text:
                            messages.append(
                                {
                                    "role": "user",
                                    "kind": "text",
                                    "content": text,
                                    "metadata": {},
                                    "created_at": ts,
                                }
                            )
                    elif rec_type == "response_item":
                        role = payload.get("role")
                        if role in ("user", "assistant"):
                            text = _extract_text_blocks(payload.get("content")).strip()
                            if text:
                                messages.append(
                                    {
                                        "role": role,
                                        "kind": "text",
                                        "content": text,
                                        "metadata": {},
                                        "created_at": ts,
                                    }
                                )
    except OSError as exc:
        raise ValidationError(f"Failed reading native session transcript: {exc}") from exc

    return matched_title, messages


class ChatManager:
    def __init__(
        self,
        store: Store,
        on_status_change: Optional[StatusCallback] = None,
        on_session_updated: Optional[SessionUpdatedCallback] = None,
    ) -> None:
        self._store = store
        self._on_status_change = on_status_change
        self._on_session_updated = on_session_updated
        self._lock = threading.Lock()
        self._sessions: Dict[str, ChatSession] = {}

    def create_session(
        self,
        worktree_id: str,
        cwd: str,
        agent_type: str,
        title: Optional[str] = None,
        permission_mode: str = PermissionMode.DEFAULT.value,
        model: str = "",
        provider_session_id: str = "",
        env_overrides: Optional[Dict[str, str]] = None,
        check_binary: bool = True,
        title_source: Optional[str] = None,
    ) -> ChatSession:
        if not os.path.isdir(cwd):
            raise ValidationError(f"Worktree directory does not exist: {cwd}")
        if agent_type not in _CHAT_AGENT_TYPES:
            raise ValidationError(f"Chat mode only supports claude or codex, got: {agent_type}")
        if permission_mode not in _VALID_PERMISSION_MODES:
            raise ValidationError(f"Invalid permission_mode: {permission_mode}")
        if check_binary and resolve_binary(agent_type) is None:
            raise ValidationError(f"Executable not found on PATH: {agent_type}")

        clean_env = _validate_env_overrides(env_overrides)
        now = utc_now_iso()
        explicit_title = (title or "").strip()
        default_label = "Claude Chat" if agent_type == AgentType.CLAUDE.value else "Codex Chat"
        resolved_title_source = (
            title_source
            if title_source is not None
            else ("user" if explicit_title else "default")
        )
        record = SessionRecord(
            id=_new_id(),
            worktree_id=worktree_id,
            title=explicit_title or default_label,
            agent_type=agent_type,
            command=agent_type,
            cwd=cwd,
            tmux_session=None,
            env_overrides_json=json.dumps(redact_env_overrides(clean_env)),
            created_at=now,
            mode=SessionMode.CHAT.value,
            provider_session_id=provider_session_id.strip(),
            model=model.strip(),
            permission_mode=permission_mode,
            title_source=resolved_title_source,
            updated_at=now,
        )
        session = ChatSession(
            record=record,
            store=self._store,
            on_status_change=self._on_status_change,
            on_session_updated=self._on_session_updated,
            env_overrides=clean_env,
        )
        with self._lock:
            self._sessions[record.id] = session
        return session

    def get(self, session_id: str) -> Optional[ChatSession]:
        with self._lock:
            return self._sessions.get(session_id)

    def get_or_load(self, session_id: str) -> ChatSession:
        existing = self.get(session_id)
        if existing is not None:
            return existing
        record = self._store.get_session(session_id)
        if record is None:
            raise NotFoundError(f"Session not found: {session_id}")
        if record.mode != SessionMode.CHAT.value:
            raise ValidationError(f"Session {session_id} is not a chat session")
        session = ChatSession(
            record=record,
            store=self._store,
            on_status_change=self._on_status_change,
            on_session_updated=self._on_session_updated,
        )
        with self._lock:
            raced = self._sessions.get(session_id)
            if raced is None:
                self._sessions[session_id] = session
                return session
            return raced

    def summarize_record(self, record: SessionRecord) -> Dict[str, Any]:
        live = self.get(record.id)
        if live is not None:
            return live.summary()
        data = record.to_dict()
        data["status"] = SessionStatus.IDLE.value
        data["exit_code"] = None
        data["pid"] = None
        data["pending_approval_count"] = 0
        return data

    def send_message(
        self,
        session_id: str,
        text: str,
        permission_mode: Optional[str] = None,
        model: Optional[str] = None,
    ) -> Tuple[ChatMessage, Dict[str, Any]]:
        session = self.get_or_load(session_id)
        updates: Dict[str, Any] = {}
        if permission_mode is not None:
            if permission_mode not in _VALID_PERMISSION_MODES:
                raise ValidationError(f"Invalid permission_mode: {permission_mode}")
            if permission_mode != session.record.permission_mode:
                updates["permission_mode"] = permission_mode
        if model is not None and model.strip() != session.record.model:
            updates["model"] = model.strip()
        if updates:
            session.update_record_fields(**updates)
            if session.status == SessionStatus.IDLE:
                session.pause_adapter()
        msg = session.send_user_message(text)
        return msg, session.summary()

    def interrupt(self, session_id: str) -> None:
        session = self.get_or_load(session_id)
        session.interrupt()

    def resolve_approval(
        self,
        session_id: str,
        request_id: str,
        decision: str,
        message: str = "",
    ) -> None:
        session = self.get_or_load(session_id)
        session.resolve_approval(request_id, decision, message=message)

    def pause_for_handoff(self, session_id: str) -> None:
        live = self.get(session_id)
        if live is not None:
            live.pause_adapter()

    def import_native_session(
        self,
        worktree: Worktree,
        agent_type: str,
        provider_session_id: str,
        title: Optional[str] = None,
    ) -> ChatSession:
        derived_title, transcript = load_native_transcript(
            agent_type=agent_type,
            provider_session_id=provider_session_id,
            worktree_path=worktree.path,
        )
        explicit_title = (title or "").strip()
        chosen_title = explicit_title or derived_title
        session = self.create_session(
            worktree_id=worktree.id,
            cwd=worktree.path,
            agent_type=agent_type,
            title=chosen_title,
            provider_session_id=provider_session_id,
            check_binary=False,
            title_source="user" if explicit_title else "auto",
        )
        try:
            self._store.create_session(session.record)
            for item in transcript:
                self._store.append_chat_message(
                    session_id=session.record.id,
                    role=item["role"],
                    kind=item["kind"],
                    content=item["content"],
                    metadata=item.get("metadata"),
                    status="done",
                    created_at=item.get("created_at"),
                )
        except Exception:
            self.terminate_session(session.record.id)
            raise
        return session

    def terminate_session(self, session_id: str) -> None:
        with self._lock:
            session = self._sessions.pop(session_id, None)
        if session is not None:
            session.terminate(close_code=1000)

    def terminate_for_worktree(self, worktree_id: str) -> None:
        with self._lock:
            matching_ids = [
                sid for sid, sess in self._sessions.items() if sess.record.worktree_id == worktree_id
            ]
        for sid in matching_ids:
            self.terminate_session(sid)

    def shutdown_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            session.terminate(close_code=1001)
