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
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

from .. import __version__
from ..models import (
    ENV_KEY_RE as _ENV_KEY_RE,
    VALID_PERMISSION_MODES as _VALID_PERMISSION_MODES,
    AgentType,
    Attachment,
    PermissionMode,
    SessionStatus,
    ValidationError,
    new_id as _new_id,
    validate_env_overrides as _validate_env_overrides,
)

StatusCallback = Callable[[str, str, SessionStatus, Optional[int]], None]
SessionUpdatedCallback = Callable[[Dict[str, Any]], None]
ControlEnvProvider = Callable[[str, str], Dict[str, str]]

ORCA_CTL_ENV_KEYS = (
    "ORCA_WEB_URL",
    "ORCA_WEB_SESSION_ID",
    "ORCA_WEB_WORKTREE_ID",
    "ORCA_WEB_TOKEN",
)
ORCA_CTL_NATIVE_HINT = (
    "You are running inside Orca Web with the `orca-ctl` CLI on PATH (pre-configured for this Orca Web server).\n"
    "Commands: `repos`, `dispatch`, `sessions`, `status`, `send`, `worktree create|delete` "
    "(run `orca-ctl <cmd> --help` for flags).\n"
    "Use `orca-ctl` instead of built-in subagents or raw `claude`/`codex`/`git worktree` shell commands when the user asks to:\n"
    "- work in another registered repo, or spin up an isolated worktree/branch for a task,\n"
    "- launch or switch to a different agent type (e.g. Claude <-> Codex) or a separate persistent session visible in Orca Web,\n"
    "- inspect, check status of, or send follow-up/steer instructions to other sessions,\n"
    "- create or delete a worktree.\n"
    "Keep built-in subagents for local, ephemeral subtasks inside the current repo.\n"
    "Read-only queries (`repos`, `sessions`, `status`) are safe whenever context helps; "
    "only run mutating commands (`dispatch`, `send`, `worktree create|delete`) when aligned with the user's request."
)
_CTL_COMMAND_RE = re.compile(r"^\s*/ctl(?:\s+([\s\S]*))?$", re.IGNORECASE)


def rewrite_ctl_command(text: str, *, orca_ctl_enabled: bool) -> Tuple[str, str, bool]:
    match = _CTL_COMMAND_RE.match(text or "")
    if not match:
        return text, text.strip(), False
    if not orca_ctl_enabled:
        raise ValidationError("orca-ctl is disabled for this session; enable the orca-ctl toggle first to use /ctl")
    body = (match.group(1) or "").strip()
    if not body:
        raise ValidationError("Usage: /ctl <instruction>")
    adapter_text = f"[orca-ctl] Use `orca-ctl` to handle this request:\n{body}"
    return adapter_text, body, True

_STRIPPED_ENV_KEYS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "TMUX", "TMUX_PANE", *ORCA_CTL_ENV_KEYS)
_LEADING_MENTION_RE = re.compile(r"^(?:@\S+\s+)+")
_CHAT_AGENT_TYPES = {AgentType.CLAUDE.value, AgentType.CODEX.value}
_VALID_EFFORT_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")
_REASONING_HEADLINE_RE = re.compile(r"^\s*\*\*([^*\n]+?)\*\*\s*$")

_COLLAB_ACTION_LABELS: Dict[str, Tuple[str, str]] = {
    "spawnAgent": ("spawn", "Spawn"),
    "spawn_agent": ("spawn", "Spawn"),
    "sendInput": ("send", "Message"),
    "send_input": ("send", "Message"),
    "sendMessage": ("send", "Message"),
    "send_message": ("send", "Message"),
    "followupTask": ("send", "Follow-up"),
    "followup_task": ("send", "Follow-up"),
    "resumeAgent": ("resume", "Resume"),
    "resume_agent": ("resume", "Resume"),
    "wait": ("wait", "Wait"),
    "waitAgent": ("wait", "Wait"),
    "wait_agent": ("wait", "Wait"),
    "closeAgent": ("close", "Close"),
    "close_agent": ("close", "Close"),
    "interruptAgent": ("interrupt", "Interrupt"),
    "interrupt_agent": ("interrupt", "Interrupt"),
    "listAgents": ("list", "List"),
    "list_agents": ("list", "List"),
}

_CODEX_ITEM_TYPE_MAP: Dict[str, str] = {
    "CommandExecution": "commandExecution",
    "command_execution": "commandExecution",
    "FileChange": "fileChange",
    "file_change": "fileChange",
    "McpToolCall": "mcpToolCall",
    "mcp_tool_call": "mcpToolCall",
    "DynamicToolCall": "dynamicToolCall",
    "dynamic_tool_call": "dynamicToolCall",
    "WebSearch": "webSearch",
    "web_search": "webSearch",
    "ImageView": "imageView",
    "image_view": "imageView",
    "CollabAgentToolCall": "collabAgentToolCall",
    "collab_agent_tool_call": "collabAgentToolCall",
    "SubAgentActivity": "subAgentActivity",
    "sub_agent_activity": "subAgentActivity",
    "Reasoning": "reasoning",
    "Plan": "plan",
    "AgentMessage": "agentMessage",
    "agent_message": "agentMessage",
    "UserMessage": "userMessage",
    "user_message": "userMessage",
    "ContextCompaction": "contextCompaction",
    "context_compaction": "contextCompaction",
}

_CODEX_FIELD_KEY_MAP: Dict[str, str] = {
    "aggregated_output": "aggregatedOutput",
    "exit_code": "exitCode",
    "command_actions": "commandActions",
    "receiver_thread_ids": "receiverThreadIds",
    "agents_states": "agentsStates",
    "agent_thread_id": "agentThreadId",
    "agent_path": "agentPath",
    "reasoning_effort": "reasoningEffort",
    "content_items": "contentItems",
    "summary_text": "summary",
}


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


def _extract_reasoning_headline(text: str) -> str:
    if not isinstance(text, str) or not text:
        return ""
    for line in reversed(text.splitlines()):
        match = _REASONING_HEADLINE_RE.match(line)
        if match:
            headline = _compact_single_line(match.group(1), limit=72)
            if headline:
                return headline
    return ""


def _normalize_codex_rollout_item(raw: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    source = raw
    unwrapped_type = ""
    if "type" not in raw and len(raw) == 1:
        only_key, only_val = next(iter(raw.items()))
        if isinstance(only_val, dict) and only_key in _CODEX_ITEM_TYPE_MAP:
            unwrapped_type = _CODEX_ITEM_TYPE_MAP[only_key]
            source = only_val
    normalized: Dict[str, Any] = {}
    for key, val in source.items():
        mapped_key = _CODEX_FIELD_KEY_MAP.get(key, key)
        if mapped_key not in normalized or key == mapped_key:
            normalized[mapped_key] = val
    raw_type = unwrapped_type or str(normalized.get("type") or "")
    if raw_type:
        normalized["type"] = _CODEX_ITEM_TYPE_MAP.get(raw_type, raw_type)
    return normalized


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


def _attach_truncated_output(meta: Dict[str, Any], raw_output: str) -> None:
    capped, truncated = _truncate_tool_output(raw_output)
    meta["output"] = capped
    if truncated:
        meta["output_truncated"] = True


def _build_context_usage(used_tokens: int, context_window: int) -> Optional[Dict[str, Any]]:
    if context_window <= 0:
        return None
    used_int = int(used_tokens or 0)
    cw_int = int(context_window)
    return {
        "used_tokens": used_int,
        "context_window": cw_int,
        "percent": min(100.0, round((used_int / cw_int) * 100.0, 1)),
    }


def _match_question_answers(
    questions: List[Dict[str, Any]],
    answers: Optional[Dict[str, Any]],
    *,
    key_by: str,
) -> Dict[str, Any]:
    raw_answers = answers if isinstance(answers, dict) else {}
    matched: Dict[str, Any] = {}
    known_keys: Set[str] = set()
    for q in questions:
        if not isinstance(q, dict):
            continue
        qid, qtext = str(q.get("id") or ""), str(q.get("question") or "")
        known_keys.update((qid, qtext))
        val = raw_answers[qid] if (qid and qid in raw_answers) else (raw_answers[qtext] if (qtext and qtext in raw_answers) else None)
        target_key = (qtext or qid) if key_by == "question" else qid
        if val is not None and target_key:
            matched[target_key] = val
    for key, val in raw_answers.items():
        if val is not None and str(key) not in matched and str(key) not in known_keys:
            matched[str(key)] = val
    return matched


def _build_subagent_activity_card_meta(
    call_id: str,
    cwd: str,
    *,
    agent_tid: str = "",
    agent_path: str = "",
    nickname: str = "",
    act_kind: str = "",
    model: str = "",
    effort: str = "",
) -> Tuple[str, Dict[str, Any]]:
    base_name = agent_path.rsplit("/", 1)[-1].strip() if agent_path else ""
    role = nickname or base_name or "Subagent"
    title = nickname or base_name or agent_path or "Subagent"
    tool_input = {
        k: v
        for k, v in (
            ("kind", act_kind),
            ("agentThreadId", agent_tid),
            ("agentPath", agent_path),
            ("agentNickname", nickname),
            ("model", model),
            ("reasoningEffort", effort),
        )
        if v
    }
    extra: Dict[str, Any] = {
        "tool_use_id": call_id,
        "item_id": call_id,
        "is_subagent": True,
        "subagent_action": "spawn",
        "subagent_role": role,
        "subagent_title": title,
        "subagent_activity": act_kind.lower() if act_kind else "started",
    }
    for k, v in (("subagent_path", agent_path), ("subagent_model", model), ("subagent_effort", effort)):
        if v:
            extra[k] = v
    if agent_tid:
        extra["receiver_thread_ids"] = [agent_tid]
    return title, _build_tool_metadata("subAgentActivity", tool_input, cwd, title, extra)


def _patch_subagent_card_meta(
    meta: Dict[str, Any],
    *,
    agent_path: str = "",
    nickname: str = "",
    agent_name: str = "",
    model: str = "",
    effort: str = "",
    activity: str = "",
    agent_tid: str = "",
    patch_title: bool = False,
) -> bool:
    changed = False
    if activity and meta.get("subagent_activity") != activity:
        meta["subagent_activity"] = activity
        changed = True
    for key, val in (("subagent_path", agent_path), ("subagent_model", model), ("subagent_effort", effort)):
        if val and not meta.get(key):
            meta[key] = val
            changed = True
    label = nickname or agent_name
    if label and meta.get("subagent_role") in ("", "Spawn", "Subagent"):
        meta["subagent_role"] = label
        changed = True
    if patch_title and label and meta.get("subagent_title") in ("", "Spawn subagent", "Subagent"):
        meta["subagent_title"] = label
        changed = True
    if agent_tid:
        rids = list(meta.get("receiver_thread_ids") or [])
        if agent_tid not in rids:
            rids.append(agent_tid)
            meta["receiver_thread_ids"] = rids
            changed = True
    return changed


def _build_claude_tool_use_meta(
    tool_id: str,
    tool_name: str,
    tool_input: Dict[str, Any],
    cwd: str,
    *,
    parent_id: str = "",
    uuid_str: str = "",
    track_background: bool = True,
) -> Tuple[str, Dict[str, Any], bool]:
    summary = _summarize_tool_call(tool_name, tool_input, cwd=cwd)
    extra: Dict[str, Any] = {"tool_use_id": tool_id} if tool_id else {}
    if parent_id:
        extra["parent_tool_use_id"] = parent_id
    elif uuid_str:
        extra["provider_uuid"] = uuid_str
    sub_meta = _extract_subagent_tool_meta(tool_name, tool_input)
    is_background = bool(sub_meta and track_background and tool_input.get("run_in_background") is True)
    if sub_meta:
        extra.update(sub_meta)
        if is_background:
            extra["subagent_background"] = True
    return summary, _build_tool_metadata(tool_name, tool_input, cwd, summary=summary, extra=extra or None), is_background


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
            kind_val = change.get("kind")
            kind_type = (
                str(kind_val.get("type") or "").strip().lower()
                if isinstance(kind_val, dict)
                else str(kind_val or "").strip().lower()
            )
            diff_lines = raw_diff.splitlines()
            has_unified_header = any(
                line.startswith("@@ ") or line.startswith("diff --git ")
                for line in diff_lines
            ) or (
                len(diff_lines) >= 2
                and diff_lines[0].startswith("--- ")
                and diff_lines[1].startswith("+++ ")
            )
            if kind_type in ("add", "delete") and not has_unified_header:
                label = _display_tool_path(change.get("path") or change.get("file_path") or "", cwd) or "file"
                if kind_type == "add":
                    adds, dels, synth_diff = _unified_diff_stats("", raw_diff, label)
                else:
                    adds, dels, synth_diff = _unified_diff_stats(raw_diff, "", label)
                if synth_diff:
                    diff_parts.append(synth_diff)
                    total_adds += adds
                    total_dels += dels
                    continue
            diff_parts.append(raw_diff)
            for line in diff_lines:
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


def _extract_command_action_types(item: Dict[str, Any]) -> List[str]:
    raw_actions = item.get("commandActions")
    if raw_actions is None:
        raw_actions = item.get("command_actions")
    if not isinstance(raw_actions, list):
        return []
    action_types: List[str] = []
    for act in raw_actions:
        if isinstance(act, dict):
            atype = str(act.get("type") or "").strip()
        elif isinstance(act, str):
            atype = act.strip()
        else:
            atype = ""
        if atype and atype not in action_types:
            action_types.append(atype)
    return action_types


def _summarize_collab_item(
    item: Dict[str, Any],
    cwd: str,
    item_id: str,
    is_completed: bool,
) -> Tuple[str, str, Dict[str, Any]]:
    tool_raw = str(item.get("tool") or "spawnAgent").strip()
    action_key, action_label = _COLLAB_ACTION_LABELS.get(tool_raw, (tool_raw.lower(), tool_raw))
    is_subagent = action_key == "spawn"
    prompt = str(item.get("prompt") or "").strip()
    model = str(item.get("model") or "").strip()
    effort = str(item.get("reasoningEffort") or item.get("reasoning_effort") or "").strip()
    raw_receivers = item.get("receiverThreadIds")
    if raw_receivers is None:
        raw_receivers = item.get("receiver_thread_ids")
    receivers = [str(r).strip() for r in (raw_receivers or []) if isinstance(r, str) and r.strip()]
    raw_states = (
        item.get("agentsStates")
        if isinstance(item.get("agentsStates"), dict)
        else (item.get("agents_states") if isinstance(item.get("agents_states"), dict) else {})
    )
    states_list: List[Dict[str, str]] = []
    output_lines: List[str] = []
    for tid, st in raw_states.items():
        if not isinstance(st, dict):
            continue
        st_status = str(st.get("status") or "").strip()
        st_msg = str(st.get("message") or "").strip()
        states_list.append({"thread_id": str(tid), "status": st_status, "message": st_msg})
        if st_msg:
            output_lines.append(f"[{st_status or 'done'}] {st_msg}")
        elif st_status:
            output_lines.append(f"[{st_status}] {tid}")
    tool_input: Dict[str, Any] = {"tool": tool_raw}
    if prompt:
        tool_input["prompt"] = prompt
    if model:
        tool_input["model"] = model
    if receivers:
        tool_input["receiverThreadIds"] = receivers
    extra: Dict[str, Any] = {
        "tool_use_id": item_id,
        "item_id": item_id,
        "is_subagent": is_subagent,
        "subagent_action": action_key,
    }
    if receivers:
        extra["receiver_thread_ids"] = receivers
    if states_list:
        extra["subagent_states"] = states_list
    if output_lines:
        extra["output"] = "\n\n".join(output_lines)

    if is_subagent:
        if prompt:
            title_text = _compact_single_line(prompt, limit=90)
        elif receivers:
            noun = "subagent" if len(receivers) == 1 else "subagents"
            title_text = f"{action_label} {len(receivers)} {noun}"
        else:
            title_text = f"{action_label} subagent"
        summary = f"{action_label}: {title_text}" if prompt else title_text
        extra["subagent_role"] = action_label
        extra["subagent_title"] = title_text
        if model:
            extra["subagent_model"] = model
        if effort:
            extra["subagent_effort"] = effort
        if prompt:
            extra["subagent_prompt"] = prompt
        return "tool_use", summary, _build_tool_metadata("collabAgentToolCall", tool_input, cwd, summary, extra)

    if action_key == "send":
        summary = (
            f"Send input to subagent: {_compact_single_line(prompt, limit=70)}"
            if prompt
            else "Send input to subagent"
        )
    else:
        summary = {
            "wait": "Wait for subagents",
            "close": "Close subagent",
            "resume": "Resume subagent",
            "list": "List subagents",
            "interrupt": "Interrupt subagent",
        }.get(action_key, f"{action_label} subagent")
    if not output_lines and action_key == "wait" and (
        is_completed or str(item.get("status") or "").strip().lower() in ("completed", "done")
    ):
        extra["output"] = "Finished waiting"
    return "tool_use", summary, _build_tool_metadata("collabAgentToolCall", tool_input, cwd, summary, extra)


def _summarize_codex_item_data(
    item: Dict[str, Any],
    cwd: str,
    item_id: str = "",
    allow_empty_text: bool = False,
    is_completed: bool = False,
) -> Tuple[str, str, Dict[str, Any]]:
    itype = str(item.get("type") or "")
    if itype == "commandExecution":
        raw_cmd = item.get("command") or ""
        cmd = " ".join(str(x) for x in raw_cmd) if isinstance(raw_cmd, list) else str(raw_cmd)
        summary = _summarize_tool_call("commandExecution", {"command": cmd})
        extra: Dict[str, Any] = {}
        raw_out = None
        if isinstance(item.get("aggregatedOutput"), str):
            raw_out = item["aggregatedOutput"]
        elif isinstance(item.get("output"), str):
            raw_out = item["output"]
        if raw_out is not None:
            _attach_truncated_output(extra, raw_out)
        if item.get("exitCode") is not None:
            extra["exit_code"] = item["exitCode"]
        action_types = _extract_command_action_types(item)
        if action_types:
            extra["command_actions"] = action_types
        return "tool_use", summary, _build_tool_metadata("commandExecution", {"command": cmd}, cwd, summary, extra)
    if itype == "fileChange":
        changes = item.get("changes") if isinstance(item.get("changes"), list) else []
        summary = _summarize_tool_call("fileChange", {"changes": changes}, cwd=cwd)
        extra = {}
        if isinstance(item.get("output"), str):
            _attach_truncated_output(extra, item["output"])
        return (
            "tool_use",
            summary,
            _build_tool_metadata("fileChange", {"changes": changes}, cwd, summary, extra or None),
        )
    if itype in ("mcpToolCall", "dynamicToolCall"):
        tool_name = str(item.get("tool") or item.get("name") or itype)
        args = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
        summary = _summarize_tool_call(tool_name, args, cwd=cwd)
        extra = {"server": item.get("server", "")} if itype == "mcpToolCall" else {}
        if item.get("error"):
            err_val = item["error"]
            err_str = (
                err_val.get("message")
                if isinstance(err_val, dict) and err_val.get("message")
                else (err_val if isinstance(err_val, str) else json.dumps(err_val, separators=(",", ":")))
            )
            _attach_truncated_output(extra, str(err_str))
            extra["is_error"] = True
        elif "result" in item:
            res = item["result"]
            raw_out = res if isinstance(res, str) else json.dumps(res, separators=(",", ":"))
            _attach_truncated_output(extra, raw_out)
        elif isinstance(item.get("contentItems"), list):
            _attach_truncated_output(extra, _extract_text_blocks(item.get("contentItems")))
        return "tool_use", summary, _build_tool_metadata(tool_name, args, cwd, summary, extra)
    if itype == "collabAgentToolCall":
        return _summarize_collab_item(item, cwd, item_id, is_completed)
    if itype == "webSearch":
        query = str(item.get("query") or "").strip()
        summary = f"Web search: {_compact_single_line(query, limit=80)}" if query else "Web search"
        extra_ws: Dict[str, Any] = {}
        action = item.get("action")
        raw_results = item.get("results")
        if raw_results is None and isinstance(action, dict):
            raw_results = action.get("results")
        search_results: List[Dict[str, str]] = []
        if isinstance(raw_results, list):
            for res_item in raw_results:
                if not isinstance(res_item, dict):
                    continue
                r_title = str(res_item.get("title") or "").strip()
                r_url = str(res_item.get("url") or "").strip()
                if r_title or r_url:
                    search_results.append({"title": r_title or r_url, "url": r_url})
        if search_results:
            extra_ws["search_results"] = search_results
        if action is not None:
            extra_ws["action"] = action
        return (
            "tool_use",
            summary,
            _build_tool_metadata("webSearch", {"query": query}, cwd, summary, extra_ws or None),
        )
    if itype == "imageView":
        path = str(item.get("path") or "").strip()
        summary = _summarize_tool_call("Read", {"path": path}, cwd=cwd)
        return "tool_use", summary, _build_tool_metadata("imageView", {"path": path}, cwd, summary)
    if itype == "reasoning":
        reasoning_text = _extract_text_blocks(item.get("summary") or item.get("text") or item.get("content"))
        return ("thinking", reasoning_text, {}) if (reasoning_text.strip() or allow_empty_text) else ("skip", "", {})
    if itype == "plan":
        plan_text = _extract_text_blocks(item.get("text") or item.get("content"))
        return ("plan", plan_text, {}) if (plan_text.strip() or allow_empty_text) else ("skip", "", {})
    if itype == "agentMessage":
        msg_text = _extract_text_blocks(item.get("text") or item.get("content"))
        return ("text", msg_text, {}) if (msg_text.strip() or allow_empty_text) else ("skip", "", {})
    fallback_text = _extract_text_blocks(item.get("text") or item.get("content"))
    if not fallback_text.strip():
        return "skip", "", {}
    return "text", fallback_text, {}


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
            except (OSError, ValueError):
                pass


def _write_json_line(
    write_lock: threading.Lock,
    proc: Optional[subprocess.Popen[str]],
    payload: Dict[str, Any],
    err_cls: type,
    closed_msg: str,
    fail_prefix: str,
) -> None:
    raw = json.dumps(payload, separators=(",", ":")) + "\n"
    with write_lock:
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise err_cls(closed_msg)
        try:
            proc.stdin.write(raw)
            proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise err_cls(f"{fail_prefix}: {exc}") from exc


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
    except (OSError, ValueError):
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
    except (OSError, ValueError):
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
            except (OSError, ValueError):
                pass
    code = _kill_process_group(proc, timeout=1.0)
    cur = threading.current_thread()
    if reader_thread is not None and cur is not reader_thread:
        reader_thread.join(timeout=2.0)
    if stderr_thread is not None and cur is not stderr_thread:
        stderr_thread.join(timeout=1.0)
    with write_lock:
        _close_proc_pipes(proc)
    return code


def _finalize_pipe_process(
    proc: subprocess.Popen[str],
    write_lock: threading.Lock,
    stop_event: threading.Event,
    stderr_thread: Optional[threading.Thread],
    state_lock: threading.Lock,
    stderr_tail: List[str],
    should_notify: bool = True,
) -> Tuple[Optional[int], str]:
    exit_code = (
        _kill_process_group(proc, timeout=0.5)
        if stop_event.is_set()
        else _wait_or_kill_process(proc, timeout=1.5)
    )
    if should_notify and not stop_event.is_set():
        if stderr_thread is not None and threading.current_thread() is not stderr_thread:
            stderr_thread.join(timeout=1.0)
        with write_lock:
            _close_proc_pipes(proc)
        with state_lock:
            err_text = "\n".join(stderr_tail[-5:])
        return exit_code, err_text
    return exit_code, ""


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
