from __future__ import annotations

import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import select
import subprocess
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

from .. import __version__
from ..models import AgentType, NotFoundError, ValidationError, resolve_binary, utc_now_iso
from ..store import Store
from .common import (
    _CHAT_AGENT_TYPES,
    _build_agent_env,
    _build_tool_metadata,
    _close_proc_pipes,
    _extract_subagent_tool_meta,
    _extract_text_blocks,
    _kill_process_group,
    _summarize_tool_call,
    derive_session_title,
)

_CAPABILITY_CACHE_LOCK = threading.Lock()
_CAPABILITY_CACHE_PATH: Optional[str] = None
_CAPABILITY_CACHE_VAL: Optional[Dict[str, Any]] = None

_TOML_MODEL_RE = re.compile(r'^\s*model\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)
_EMPTY_MODEL_CACHE_TTL = 15.0
_MODEL_CATALOG_CACHE_LOCK = threading.Lock()
_MODEL_CATALOG_CACHE: Dict[str, Tuple[Tuple[str, str], List[Dict[str, Any]], Optional[float]]] = {}
_SLASH_CACHE_TTL = 120.0
_EMPTY_SLASH_CACHE_TTL = 15.0
_SLASH_CACHE_MAX = 64
_SLASH_CATALOG_CACHE_LOCK = threading.Lock()
_SLASH_CATALOG_CACHE: Dict[Tuple[str, str, str, str], Tuple[List[Dict[str, Any]], float]] = {}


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
            return copy.deepcopy(_CAPABILITY_CACHE_VAL)

    claude_bin = resolve_binary("claude")
    claude_info: Dict[str, Any] = {"available": False, "version": "", "stream_json": False}
    if claude_bin:
        code, version = _run_probe([claude_bin, "--version"])
        claude_info = {"available": True, "version": version, "stream_json": code == 0}

    codex_bin = resolve_binary("codex")
    codex_info: Dict[str, Any] = {"available": False, "version": "", "app_server": False}
    if codex_bin:
        _, version = _run_probe([codex_bin, "--version"])
        help_code, _ = _run_probe([codex_bin, "app-server", "--help"])
        codex_info = {"available": True, "version": version, "app_server": help_code == 0}

    result = {"claude": claude_info, "codex": codex_info}
    with _CAPABILITY_CACHE_LOCK:
        _CAPABILITY_CACHE_PATH = current_path
        _CAPABILITY_CACHE_VAL = result
    return copy.deepcopy(result)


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
            text=False,
            bufsize=0,
            start_new_session=True,
        )
        assert proc.stdin is not None and proc.stdout is not None
        req = {
            "type": "control_request",
            "request_id": "orca_models_init",
            "request": {"subtype": "initialize"},
        }
        proc.stdin.write((json.dumps(req) + "\n").encode("utf-8"))
        proc.stdin.flush()
        deadline = time.monotonic() + 2.5
        obj = _read_matching_json(
            proc.stdout,
            deadline,
            lambda o: (
                o.get("type") == "control_response"
                and isinstance(o.get("response"), dict)
                and o["response"].get("request_id") == "orca_models_init"
            ),
        )
        if obj is None:
            return []
        inner = obj["response"].get("response")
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
                text=False,
                bufsize=0,
                start_new_session=True,
            )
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
            deadline = time.monotonic() + 2.5
            stdout_buf = bytearray()
            init_resp = _read_matching_json(
                proc.stdout,
                deadline,
                lambda o: o.get("id") == 1 and "result" in o,
                buf=stdout_buf,
            )
            if init_resp is not None:
                proc.stdin.write(
                    (json.dumps({"jsonrpc": "2.0", "method": "initialized", "params": {}}) + "\n").encode("utf-8")
                )
                proc.stdin.write(
                    (json.dumps({"jsonrpc": "2.0", "id": 2, "method": "model/list", "params": {}}) + "\n").encode("utf-8")
                )
                proc.stdin.flush()
                list_resp = _read_matching_json(
                    proc.stdout,
                    deadline,
                    lambda o: o.get("id") == 2,
                    buf=stdout_buf,
                )
                if list_resp is not None:
                    res = list_resp.get("result")
                    parsed = _parse_codex_model_entries(res.get("data") if isinstance(res, dict) else None)
                    if parsed:
                        return parsed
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


def _merge_model_item(target: List[Dict[str, Any]], seen: Set[str], item: Dict[str, Any]) -> None:
    mid = str(item.get("id") or "").strip()
    if not mid or mid in seen:
        return
    seen.add(mid)
    resolved = str(item.get("resolved_model") or "").strip()
    if resolved:
        seen.add(resolved)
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


def _get_cached_or_probe_models(
    provider: str,
    bin_path: Optional[str],
    probe_fn: Callable[[Optional[str]], List[Dict[str, Any]]],
    force_refresh: bool,
) -> List[Dict[str, Any]]:
    key = (os.environ.get("PATH", ""), bin_path or "")
    now = time.monotonic()
    with _MODEL_CATALOG_CACHE_LOCK:
        cached = _MODEL_CATALOG_CACHE.get(provider)
        if not force_refresh and cached is not None:
            cached_key, cached_items, expires_at = cached
            if cached_key == key and (expires_at is None or now < expires_at):
                return copy.deepcopy(cached_items)

    items = probe_fn(bin_path)
    expires_at = None if items else (time.monotonic() + _EMPTY_MODEL_CACHE_TTL)
    with _MODEL_CATALOG_CACHE_LOCK:
        _MODEL_CATALOG_CACHE[provider] = (key, copy.deepcopy(items), expires_at)
    return items


def _short_command_description(raw: Any, limit: int = 140) -> str:
    if not isinstance(raw, str):
        return ""
    clean = " ".join(raw.split()).strip()
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


def _parse_claude_commands(raw_entries: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_entries, list):
        return []
    items: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for entry in raw_entries:
        if isinstance(entry, str):
            name = entry.strip().lstrip("/")
            desc = ""
            hint = ""
            aliases: List[str] = []
            scope = "builtin"
        elif isinstance(entry, dict):
            name = str(entry.get("name") or "").strip().lstrip("/")
            desc = str(entry.get("description") or "").strip()
            hint = str(entry.get("argumentHint") or entry.get("argument_hint") or "").strip()
            raw_aliases = entry.get("aliases")
            aliases = (
                [str(a).strip().lstrip("/") for a in raw_aliases if isinstance(a, str) and a.strip()]
                if isinstance(raw_aliases, list)
                else []
            )
            scope = "builtin" if entry.get("builtin", True) else "custom"
        else:
            continue
        if not name or name.startswith("__") or name in seen:
            continue
        if desc.lower().startswith("(removed)"):
            continue
        seen.add(name)
        items.append(
            {
                "name": name,
                "prefix": "/",
                "insert_text": f"/{name}",
                "description": _short_command_description(desc),
                "argument_hint": hint,
                "aliases": aliases,
                "scope": scope,
            }
        )
    return items


def _probe_claude_commands(claude_bin: Optional[str], cwd: Optional[str]) -> List[Dict[str, Any]]:
    if not claude_bin:
        return []
    proc = None
    run_cwd = cwd if cwd and Path(cwd).is_dir() else None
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
            cwd=run_cwd,
            env=_build_agent_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=False,
            bufsize=0,
            start_new_session=True,
        )
        assert proc.stdin is not None and proc.stdout is not None
        req = {
            "type": "control_request",
            "request_id": "orca_commands_init",
            "request": {"subtype": "initialize"},
        }
        proc.stdin.write((json.dumps(req) + "\n").encode("utf-8"))
        proc.stdin.flush()
        deadline = time.monotonic() + 3.0
        obj = _read_matching_json(
            proc.stdout,
            deadline,
            lambda o: (
                o.get("type") == "control_response"
                and isinstance(o.get("response"), dict)
                and o["response"].get("request_id") == "orca_commands_init"
            ),
        )
        if obj is None:
            return []
        inner = obj["response"].get("response")
        raw_commands = inner.get("commands") if isinstance(inner, dict) else None
        return _parse_claude_commands(raw_commands)
    except (OSError, ValueError):
        return []
    finally:
        if proc is not None:
            _kill_process_group(proc, timeout=0.5)
            _close_proc_pipes(proc)


def _parse_codex_skills(raw_result: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_result, dict):
        return []
    buckets = raw_result.get("data")
    if not isinstance(buckets, list):
        return []
    items: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for bucket in buckets:
        if not isinstance(bucket, dict):
            continue
        skills = bucket.get("skills")
        if not isinstance(skills, list):
            continue
        for entry in skills:
            if not isinstance(entry, dict):
                continue
            if entry.get("enabled") is False:
                continue
            name = str(entry.get("name") or "").strip().lstrip("$/")
            if not name or name.startswith("__") or name in seen:
                continue
            iface = entry.get("interface") if isinstance(entry.get("interface"), dict) else {}
            desc = str(iface.get("shortDescription") or entry.get("description") or "").strip()
            display_name = str(iface.get("displayName") or "").strip()
            aliases = [display_name] if display_name and display_name.lower() != name.lower() else []
            scope = str(entry.get("scope") or "skill").strip() or "skill"
            seen.add(name)
            items.append(
                {
                    "name": name,
                    "prefix": "$",
                    "insert_text": f"${name}",
                    "description": _short_command_description(desc),
                    "argument_hint": "",
                    "aliases": aliases,
                    "scope": scope,
                }
            )
    return items


def _probe_codex_skills(codex_bin: Optional[str], cwd: Optional[str]) -> List[Dict[str, Any]]:
    if not codex_bin:
        return []
    proc = None
    run_cwd = cwd if cwd and Path(cwd).is_dir() else None
    try:
        proc = subprocess.Popen(
            [codex_bin, "app-server"],
            cwd=run_cwd,
            env=_build_agent_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=False,
            bufsize=0,
            start_new_session=True,
        )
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
        deadline = time.monotonic() + 3.0
        stdout_buf = bytearray()
        init_resp = _read_matching_json(
            proc.stdout,
            deadline,
            lambda o: o.get("id") == 1 and "result" in o,
            buf=stdout_buf,
        )
        if init_resp is None:
            return []
        proc.stdin.write(
            (json.dumps({"jsonrpc": "2.0", "method": "initialized", "params": {}}) + "\n").encode("utf-8")
        )
        skills_params: Dict[str, Any] = {"cwds": [run_cwd]} if run_cwd else {}
        proc.stdin.write(
            (
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "skills/list", "params": skills_params})
                + "\n"
            ).encode("utf-8")
        )
        proc.stdin.flush()
        list_resp = _read_matching_json(
            proc.stdout,
            deadline,
            lambda o: o.get("id") == 2,
            buf=stdout_buf,
        )
        if list_resp is None:
            return []
        return _parse_codex_skills(list_resp.get("result"))
    except (OSError, ValueError):
        return []
    finally:
        if proc is not None:
            _kill_process_group(proc, timeout=0.5)
            _close_proc_pipes(proc)


def discover_slash_commands(
    agent_type: str,
    cwd: Optional[str] = None,
    force_refresh: bool = False,
) -> List[Dict[str, Any]]:
    if agent_type not in _CHAT_AGENT_TYPES:
        return []
    bin_path = resolve_binary(agent_type) or ""
    norm_cwd = str(Path(cwd).resolve()) if cwd and Path(cwd).is_dir() else ""
    cache_key = (agent_type, os.environ.get("PATH", ""), bin_path, norm_cwd)
    now = time.monotonic()
    with _SLASH_CATALOG_CACHE_LOCK:
        cached = _SLASH_CATALOG_CACHE.get(cache_key)
        if not force_refresh and cached is not None:
            cached_items, expires_at = cached
            if now < expires_at:
                return copy.deepcopy(cached_items)

    if agent_type == AgentType.CLAUDE.value:
        items = _probe_claude_commands(bin_path or None, norm_cwd or None)
    else:
        items = _probe_codex_skills(bin_path or None, norm_cwd or None)

    ttl = _SLASH_CACHE_TTL if items else _EMPTY_SLASH_CACHE_TTL
    with _SLASH_CATALOG_CACHE_LOCK:
        if len(_SLASH_CATALOG_CACHE) >= _SLASH_CACHE_MAX and cache_key not in _SLASH_CATALOG_CACHE:
            oldest_key = next(iter(_SLASH_CATALOG_CACHE))
            _SLASH_CATALOG_CACHE.pop(oldest_key, None)
        _SLASH_CATALOG_CACHE[cache_key] = (copy.deepcopy(items), time.monotonic() + ttl)
    return items


def discover_available_models(
    store: Optional[Store] = None,
    force_refresh: bool = False,
) -> Dict[str, List[Dict[str, Any]]]:
    claude_bin = resolve_binary("claude")
    codex_bin = resolve_binary("codex")
    probed = {
        AgentType.CLAUDE.value: _get_cached_or_probe_models(
            AgentType.CLAUDE.value, claude_bin, _probe_claude_models, force_refresh
        ),
        AgentType.CODEX.value: _get_cached_or_probe_models(
            AgentType.CODEX.value, codex_bin, _probe_codex_models, force_refresh
        ),
    }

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

    return {AgentType.CLAUDE.value: claude_models, AgentType.CODEX.value: codex_models}


def _iso_from_mtime(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
    except OSError:
        return utc_now_iso()


def _iter_jsonl_dicts(path: Path, max_lines: Optional[int] = None) -> Iterator[Dict[str, Any]]:
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for idx, line in enumerate(fh):
            if max_lines is not None and idx > max_lines:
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


def _parse_claude_jsonl_meta(path: Path, target_cwd: str) -> Optional[Dict[str, Any]]:
    matched_cwd: Optional[str] = None
    session_id = path.stem
    first_prompt = ""
    last_ts = ""
    msg_count = 0
    try:
        for obj in _iter_jsonl_dicts(path, max_lines=500):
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
                    raw = msg_obj.get("content") if isinstance(msg_obj, dict) else obj.get("content")
                    text = _extract_text_blocks(raw).strip()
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
        for obj in _iter_jsonl_dicts(path, max_lines=500):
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
    sources = (
        (home / ".claude" / "projects", _parse_claude_jsonl_meta),
        (home / ".codex" / "sessions", _parse_codex_jsonl_meta),
    )
    for base_dir, parser in sources:
        for path in _collect_recent_jsonl(base_dir):
            meta = parser(path, target_cwd)
            if meta is None:
                continue
            key = (meta["agent_type"], meta["provider_session_id"])
            if key not in seen:
                seen.add(key)
                results.append(meta)
    results.sort(key=lambda item: item.get("updated_at", ""), reverse=True)
    return results[: max(1, min(limit, 100))]


def _parse_claude_transcript_entry(
    obj: Dict[str, Any],
    ts: str,
    worktree_path: str,
    messages: List[Dict[str, Any]],
) -> None:
    rec_type = obj.get("type")
    msg_obj = obj.get("message") if isinstance(obj.get("message"), dict) else {}
    content = msg_obj.get("content", obj.get("content"))
    raw_parent = obj.get("parent_tool_use_id") or obj.get("parentToolUseID")
    parent_id = raw_parent.strip() if isinstance(raw_parent, str) and raw_parent.strip() else ""
    is_sidechain = bool(obj.get("isSidechain") or parent_id)
    raw_uuid = obj.get("uuid") or msg_obj.get("uuid")
    uuid_str = "" if is_sidechain else (raw_uuid.strip() if isinstance(raw_uuid, str) and raw_uuid.strip() else "")
    base_meta: Dict[str, Any] = {}
    if parent_id:
        base_meta["parent_tool_use_id"] = parent_id
    elif uuid_str:
        base_meta["provider_uuid"] = uuid_str
    if rec_type == "user":
        if is_sidechain:
            return
        text = _extract_text_blocks(content).strip()
        if text:
            messages.append(
                {"role": "user", "kind": "text", "content": text, "metadata": dict(base_meta), "created_at": ts}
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
                            "metadata": dict(base_meta),
                            "created_at": ts,
                        }
                    )
                elif btype == "text" and blk.get("text"):
                    messages.append(
                        {
                            "role": "assistant",
                            "kind": "text",
                            "content": str(blk["text"]),
                            "metadata": dict(base_meta),
                            "created_at": ts,
                        }
                    )
                elif btype == "tool_use":
                    tname = str(blk.get("name") or "tool")
                    tinput = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                    summary = _summarize_tool_call(tname, tinput, cwd=worktree_path)
                    extra: Dict[str, Any] = dict(base_meta)
                    tid = blk.get("id")
                    if isinstance(tid, str) and tid.strip():
                        extra["tool_use_id"] = tid.strip()
                    sub_meta = _extract_subagent_tool_meta(tname, tinput)
                    if sub_meta:
                        extra.update(sub_meta)
                    tmeta = _build_tool_metadata(tname, tinput, worktree_path, summary=summary, extra=extra or None)
                    messages.append(
                        {"role": "assistant", "kind": "tool_use", "content": summary, "metadata": tmeta, "created_at": ts}
                    )
        else:
            text = _extract_text_blocks(content).strip()
            if text:
                messages.append(
                    {"role": "assistant", "kind": "text", "content": text, "metadata": dict(base_meta), "created_at": ts}
                )


def _parse_codex_transcript_entry(
    obj: Dict[str, Any],
    ts: str,
    messages: List[Dict[str, Any]],
) -> None:
    rec_type = obj.get("type")
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
    if rec_type == "event_msg" and payload.get("type") == "user_message":
        text = str(payload.get("message") or payload.get("text") or "").strip()
        if text:
            messages.append({"role": "user", "kind": "text", "content": text, "metadata": {}, "created_at": ts})
    elif rec_type == "response_item":
        role = payload.get("role")
        if role in ("user", "assistant"):
            text = _extract_text_blocks(payload.get("content")).strip()
            if text:
                messages.append({"role": role, "kind": "text", "content": text, "metadata": {}, "created_at": ts})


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
    is_claude = agent_type == AgentType.CLAUDE.value
    base_dir = home / ".claude" / "projects" if is_claude else home / ".codex" / "sessions"
    parser = _parse_claude_jsonl_meta if is_claude else _parse_codex_jsonl_meta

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
        for obj in _iter_jsonl_dicts(matched_path):
            ts = str(obj.get("timestamp") or utc_now_iso())
            if is_claude:
                _parse_claude_transcript_entry(obj, ts, worktree_path, messages)
            else:
                _parse_codex_transcript_entry(obj, ts, messages)
    except OSError as exc:
        raise ValidationError(f"Failed reading native session transcript: {exc}") from exc

    return matched_title, messages
