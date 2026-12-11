from __future__ import annotations

import difflib
import json
import os
from pathlib import Path
import re
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from ..models import Attachment, ChatMessage, SessionRecord, SessionStatus, ValidationError
from .codex_items import _extract_codex_item_payload
from .process import _BaseChatAdapter

StatusCallback = Callable[[str, str, SessionStatus, Optional[int]], None]
SessionUpdatedCallback = Callable[[Dict[str, Any]], None]
ControlEnvProvider = Callable[[str, str, str], Dict[str, str]]

_CTL_COMMAND_RE = re.compile(r"^\s*/ctl(?:\s+([\s\S]*))?$", re.IGNORECASE)
_LEADING_MENTION_RE = re.compile(r"^(?:@\S+\s+)+")
_REASONING_HEADLINE_RE = re.compile(r"^\s*\*\*([^*\n]+?)\*\*\s*$")
_MAX_TOOL_OUTPUT_BYTES = 131072
_MAX_TOOL_DIFF_CHARS = 32768


def orca_ctl_skill_path() -> str:
    return str(Path(__file__).resolve().parent.parent.parent / "skills" / "orca-ctl" / "SKILL.md")


def build_orca_ctl_pointer(skill_path: Optional[str] = None) -> str:
    resolved = skill_path or orca_ctl_skill_path()
    return (
        "The `orca-ctl` CLI is available on PATH for managing sibling workspaces and persistent sessions "
        "(parent session ID is in `$ORCA_LITE_PARENT_SESSION_ID` if set).\n"
        "When the user wants a separate visible session (new worktree/branch handoff, switching Claude <-> Codex, "
        f"working in another registered repo, or inspecting/messaging another session), read `{resolved}` first "
        "and follow it; keep built-in subagents for local ephemeral subtasks."
    )


def rewrite_ctl_command(text: str) -> Tuple[str, str, bool]:
    match = _CTL_COMMAND_RE.match(text or "")
    if not match:
        return text, text.strip(), False
    body = (match.group(1) or "").strip()
    if not body:
        raise ValidationError("Usage: /ctl <instruction>")
    skill_path = orca_ctl_skill_path()
    adapter_text = f"[orca-ctl] Read `{skill_path}` and use `orca-ctl` to handle this request:\n{body}"
    return adapter_text, body, True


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


def _extract_claude_parent_tool_use_id(obj: Dict[str, Any]) -> str:
    raw = obj.get("parent_tool_use_id") or obj.get("parentToolUseID")
    return raw.strip() if isinstance(raw, str) and raw.strip() else ""


def _extract_claude_envelope_meta(
    obj: Dict[str, Any],
    message: Optional[Dict[str, Any]] = None,
) -> Tuple[str, bool, str, Dict[str, Any]]:
    parent_id = _extract_claude_parent_tool_use_id(obj)
    is_sidechain = bool(obj.get("isSidechain") or parent_id)
    msg_dict = message if isinstance(message, dict) else {}
    raw_uuid = obj.get("uuid") or msg_dict.get("uuid")
    uuid_str = "" if is_sidechain else (raw_uuid.strip() if isinstance(raw_uuid, str) and raw_uuid.strip() else "")
    base_meta: Dict[str, Any] = {}
    if parent_id:
        base_meta["parent_tool_use_id"] = parent_id
    elif uuid_str:
        base_meta["provider_uuid"] = uuid_str
    return parent_id, is_sidechain, uuid_str, base_meta


def _sum_claude_usage_tokens(usage: Dict[str, Any]) -> int:
    return (
        int(usage.get("input_tokens") or 0)
        + int(usage.get("cache_creation_input_tokens") or 0)
        + int(usage.get("cache_read_input_tokens") or 0)
        + int(usage.get("output_tokens") or 0)
    )


def _format_turn_summary_content(
    duration_ms: Any = None,
    cost_usd: Any = None,
    *,
    is_interrupted: bool = False,
    is_error: bool = False,
    fail_overrides_stats: bool = False,
) -> str:
    if is_interrupted:
        return "Turn interrupted"
    if fail_overrides_stats and is_error:
        return "Turn failed"
    parts: List[str] = []
    if isinstance(duration_ms, (int, float)):
        parts.append(f"{duration_ms / 1000.0:.2f}s")
    if isinstance(cost_usd, (int, float)):
        parts.append(f"${cost_usd:.4f}")
    if parts:
        return " · ".join(parts)
    return "Turn failed" if is_error else "Turn completed"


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


def _summarize_codex_item_data(
    item: Dict[str, Any],
    cwd: str,
    item_id: str = "",
    allow_empty_text: bool = False,
    is_completed: bool = False,
) -> Tuple[str, str, Dict[str, Any]]:
    payload = _extract_codex_item_payload(
        item,
        cwd=cwd,
        item_id=item_id,
        allow_empty_text=allow_empty_text,
        is_completed=is_completed,
    )
    mode = payload[0]
    if mode == "direct":
        return payload[1], payload[2], payload[3]
    if mode == "text_item":
        _, kind, raw_source, allow_empty = payload
        text = _extract_text_blocks(raw_source)
        return (kind, text, {}) if (text.strip() or allow_empty) else ("skip", "", {})
    _, tool_name, summary_tool_name, tool_input, summary_override, extra, raw_out = payload
    if raw_out is not None:
        if isinstance(raw_out, tuple) and raw_out[0] == "text_blocks":
            _attach_truncated_output(extra, _extract_text_blocks(raw_out[1]))
        else:
            _attach_truncated_output(extra, str(raw_out))
    summary = (
        summary_override
        if summary_override is not None
        else _summarize_tool_call(summary_tool_name, tool_input, cwd=cwd)
    )
    return "tool_use", summary, _build_tool_metadata(tool_name, tool_input, cwd, summary, extra or None)


def _format_session_summary(
    record: SessionRecord, status: SessionStatus, exit_code: Optional[int], pending_count: int
) -> Dict[str, Any]:
    data = record.to_dict()
    data["status"] = status.value
    data["exit_code"] = exit_code
    data["pid"] = None
    data["pending_approval_count"] = pending_count
    return data


def _find_last_assistant_uuid(messages: List[ChatMessage], min_seq: Optional[int] = None) -> Optional[str]:
    for msg in reversed(messages):
        if min_seq is not None and msg.seq < min_seq:
            break
        if msg.role == "assistant":
            raw_uuid = msg.metadata.get("provider_uuid")
            if isinstance(raw_uuid, str) and raw_uuid.strip():
                return raw_uuid.strip()
    return None


def _is_steered_message(msg: ChatMessage) -> bool:
    return bool((msg.metadata or {}).get("steered"))


def _build_user_msg_meta(
    extra_metadata: Optional[Dict[str, Any]], attachments: List[Attachment], *, steered: bool = False
) -> Dict[str, Any]:
    meta: Dict[str, Any] = dict(extra_metadata) if extra_metadata else {}
    if steered:
        meta["steered"] = True
    if attachments:
        meta["attachments"] = [att.to_public_dict() for att in attachments]
    return meta


def _clone_message_attachments(
    meta: Dict[str, Any],
    target_sid: str,
    parent_sid: str,
    clone_fn: Optional[Callable[[str, str, str], Optional[Attachment]]],
    cache: Dict[str, Dict[str, Any]],
) -> None:
    raw_atts = meta.get("attachments")
    if not isinstance(raw_atts, list) or clone_fn is None:
        return
    next_atts: List[Dict[str, Any]] = []
    for item in raw_atts:
        if not isinstance(item, dict):
            continue
        src_id = str(item.get("id") or "").strip()
        if not src_id:
            continue
        if src_id in cache:
            next_atts.append(dict(cache[src_id]))
            continue
        cloned = clone_fn(src_id, target_sid, parent_sid)
        if cloned is not None:
            pub = cloned.to_public_dict()
            cache[src_id] = pub
            next_atts.append(dict(pub))
    meta["attachments"] = next_atts


__all__ = [
    "ControlEnvProvider",
    "SessionUpdatedCallback",
    "StatusCallback",
    "_BaseChatAdapter",
    "_build_tool_metadata",
    "_summarize_codex_item_data",
    "_truncate_tool_output",
    "build_orca_ctl_pointer",
    "derive_session_title",
    "orca_ctl_skill_path",
    "rewrite_ctl_command",
]
