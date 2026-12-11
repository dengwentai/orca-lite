from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from ..models import ORCA_CTL_ENV_KEYS, Attachment, PermissionMode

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

_TERMINAL_SUBAGENT_ACTIVITIES = frozenset({"completed", "failed", "interrupted", "stopped", "cancelled"})
_ACTIVE_SUBAGENT_STATES = frozenset({"", "running", "inprogress", "in_progress", "pending"})


def _compact_line(value: Any, limit: int = 100) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) > limit:
        return text[: limit - 3] + "..."
    return text


def _codex_permission_policy(mode: str, *, is_aside: bool = False) -> Tuple[str, str]:
    if is_aside:
        return "never", "read-only"
    if mode == PermissionMode.READ_ONLY.value:
        return "on-request", "read-only"
    return "never", "danger-full-access"


def _codex_orca_ctl_shell_config(
    env_overrides: Dict[str, str],
) -> Optional[Dict[str, str]]:
    if not env_overrides.get("ORCA_LITE_URL"):
        return None
    return {
        f"shell_environment_policy.set.{k}": env_overrides[k]
        for k in (*ORCA_CTL_ENV_KEYS, "PATH")
        if env_overrides.get(k)
    }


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


def _is_codex_item_failed(item: Dict[str, Any], meta: Dict[str, Any]) -> bool:
    return (
        item.get("status") == "failed"
        or bool(meta.get("is_error"))
        or (isinstance(item.get("exitCode"), int) and item.get("exitCode") != 0)
    )


def _summarize_collab_item(
    item: Dict[str, Any],
    cwd: str,
    item_id: str,
    is_completed: bool,
) -> Tuple[str, str, Dict[str, Any]]:
    del cwd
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
            title_text = _compact_line(prompt, limit=90)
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
    else:
        if action_key == "send":
            summary = (
                f"Send input to subagent: {_compact_line(prompt, limit=70)}"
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

    meta: Dict[str, Any] = {
        "tool_name": "collabAgentToolCall",
        "input": tool_input,
        "summary": summary,
        **extra,
    }
    return "tool_use", summary, meta


def _extract_codex_item_payload(
    item: Dict[str, Any],
    cwd: str,
    item_id: str = "",
    allow_empty_text: bool = False,
    is_completed: bool = False,
) -> Tuple[Any, ...]:
    itype = str(item.get("type") or "")
    if itype == "commandExecution":
        raw_cmd = item.get("command") or ""
        cmd = " ".join(str(x) for x in raw_cmd) if isinstance(raw_cmd, list) else str(raw_cmd)
        extra: Dict[str, Any] = {}
        raw_out: Any = None
        if isinstance(item.get("aggregatedOutput"), str):
            raw_out = item["aggregatedOutput"]
        elif isinstance(item.get("output"), str):
            raw_out = item["output"]
        if item.get("exitCode") is not None:
            extra["exit_code"] = item["exitCode"]
        action_types = _extract_command_action_types(item)
        if action_types:
            extra["command_actions"] = action_types
        return ("tool", "commandExecution", "commandExecution", {"command": cmd}, None, extra, raw_out)
    if itype == "fileChange":
        changes = item.get("changes") if isinstance(item.get("changes"), list) else []
        raw_out = item["output"] if isinstance(item.get("output"), str) else None
        return ("tool", "fileChange", "fileChange", {"changes": changes}, None, {}, raw_out)
    if itype in ("mcpToolCall", "dynamicToolCall"):
        tool_name = str(item.get("tool") or item.get("name") or itype)
        args = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
        extra = {"server": item.get("server", "")} if itype == "mcpToolCall" else {}
        raw_out = None
        if item.get("error"):
            err_val = item["error"]
            err_str = (
                err_val.get("message")
                if isinstance(err_val, dict) and err_val.get("message")
                else (err_val if isinstance(err_val, str) else json.dumps(err_val, separators=(",", ":")))
            )
            raw_out = str(err_str)
            extra["is_error"] = True
        elif "result" in item:
            res = item["result"]
            raw_out = res if isinstance(res, str) else json.dumps(res, separators=(",", ":"))
        elif isinstance(item.get("contentItems"), list):
            raw_out = ("text_blocks", item.get("contentItems"))
        return ("tool", tool_name, tool_name, args, None, extra, raw_out)
    if itype == "collabAgentToolCall":
        return ("direct", *_summarize_collab_item(item, cwd, item_id, is_completed))
    if itype == "webSearch":
        query = str(item.get("query") or "").strip()
        summary = f"Web search: {_compact_line(query, limit=80)}" if query else "Web search"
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
        return ("tool", "webSearch", "webSearch", {"query": query}, summary, extra_ws, None)
    if itype == "imageView":
        path = str(item.get("path") or "").strip()
        return ("tool", "imageView", "Read", {"path": path}, None, {}, None)
    if itype == "reasoning":
        return ("text_item", "thinking", item.get("summary") or item.get("text") or item.get("content"), allow_empty_text)
    if itype == "plan":
        return ("text_item", "plan", item.get("text") or item.get("content"), allow_empty_text)
    if itype == "agentMessage":
        return ("text_item", "text", item.get("text") or item.get("content"), allow_empty_text)
    return ("text_item", "text", item.get("text") or item.get("content"), False)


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
    del cwd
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
    meta: Dict[str, Any] = {
        "tool_name": "subAgentActivity",
        "input": tool_input,
        "summary": title,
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
            meta[k] = v
    if agent_tid:
        meta["receiver_thread_ids"] = [agent_tid]
    return title, meta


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


def _extract_subagent_activity_fields(
    item: Dict[str, Any],
    parent_thread_id: str = "",
) -> Optional[Dict[str, str]]:
    agent_tid = str(item.get("agentThreadId") or item.get("agent_thread_id") or "").strip()
    agent_path = str(item.get("agentPath") or item.get("agent_path") or "").strip()
    if agent_path == "/root" or (agent_tid and parent_thread_id and agent_tid == parent_thread_id):
        return None
    act_kind = str(item.get("kind") or "").strip()
    return {
        "agent_tid": agent_tid,
        "agent_path": agent_path,
        "act_kind": act_kind,
        "act_lower": act_kind.lower(),
        "model": str(item.get("model") or "").strip(),
        "effort": str(item.get("reasoningEffort") or item.get("reasoning_effort") or "").strip(),
        "agent_name": agent_path.rsplit("/", 1)[-1].strip() if agent_path else "",
    }


def _extract_subagent_thread_fields(
    thread: Dict[str, Any],
    parent_thread_id: str = "",
) -> Optional[Dict[str, str]]:
    child_tid = str(thread.get("id") or "").strip()
    if not child_tid or (parent_thread_id and child_tid == parent_thread_id):
        return None
    source = thread.get("source")
    if not isinstance(source, dict):
        return None
    sub_agent = source.get("subAgent") or source.get("sub_agent")
    if not isinstance(sub_agent, dict):
        return None
    thread_spawn = sub_agent.get("thread_spawn") or sub_agent.get("threadSpawn")
    if not isinstance(thread_spawn, dict):
        return None
    agent_path = str(
        thread.get("agentPath")
        or thread.get("agent_path")
        or thread_spawn.get("agent_path")
        or thread_spawn.get("agentPath")
        or ""
    ).strip()
    if agent_path == "/root":
        return None
    nickname = str(
        thread.get("agentNickname")
        or thread.get("agent_nickname")
        or thread_spawn.get("agent_nickname")
        or thread_spawn.get("agentNickname")
        or ""
    ).strip()
    effort = str(
        thread.get("reasoningEffort")
        or thread.get("reasoning_effort")
        or thread_spawn.get("reasoning_effort")
        or thread_spawn.get("reasoningEffort")
        or ""
    ).strip()
    return {
        "child_tid": child_tid,
        "agent_path": agent_path,
        "nickname": nickname,
        "model": str(thread.get("model") or thread_spawn.get("model") or "").strip(),
        "effort": effort,
        "base_name": agent_path.rsplit("/", 1)[-1].strip() if agent_path else "",
    }


def _reduce_subagent_activity_update(
    meta: Dict[str, Any],
    current_status: str,
    fields: Dict[str, str],
    *,
    clear_current_op_on_terminal: bool = False,
    always_running_on_start: bool = True,
) -> Tuple[bool, Optional[str]]:
    act_lower = fields["act_lower"]
    if act_lower in ("started", "interacted", "resumed"):
        if act_lower == "started" and current_status in ("done", "error"):
            return False, None
        _patch_subagent_card_meta(
            meta,
            agent_path=fields["agent_path"],
            agent_name=fields["agent_name"],
            model=fields["model"],
            effort=fields["effort"],
            activity=act_lower,
            agent_tid=fields["agent_tid"],
        )
        next_status: Optional[str] = "running" if (always_running_on_start or act_lower in ("interacted", "resumed")) else None
        return True, next_status
    _patch_subagent_card_meta(
        meta,
        agent_path=fields["agent_path"],
        agent_name=fields["agent_name"],
        model=fields["model"],
        effort=fields["effort"],
        activity=fields["act_kind"],
    )
    next_status = None
    if act_lower in _TERMINAL_SUBAGENT_ACTIVITIES:
        if clear_current_op_on_terminal:
            meta["subagent_current_op"] = ""
        next_status = "error" if act_lower == "failed" else "done"
    return True, next_status


def _are_subagent_states_settled(states: Any) -> bool:
    return bool(
        isinstance(states, list)
        and states
        and all(
            str(st.get("status") or "").strip().lower() not in _ACTIVE_SUBAGENT_STATES
            for st in states
            if isinstance(st, dict)
        )
    )


def _is_subagent_spawn_settled(meta: Dict[str, Any]) -> bool:
    act = str(meta.get("subagent_activity") or "").strip().lower()
    if act in _TERMINAL_SUBAGENT_ACTIVITIES:
        return True
    states = meta.get("subagent_states")
    if isinstance(states, list) and states:
        return _are_subagent_states_settled(states)
    return not meta.get("receiver_thread_ids")


def _merge_collab_spawn_card_meta(
    existing_meta: Dict[str, Any],
    incoming_meta: Dict[str, Any],
    *,
    existing_call_id: str = "",
    is_completed: bool = False,
    failed: bool = False,
) -> Optional[str]:
    if incoming_meta.get("subagent_prompt"):
        existing_meta["subagent_prompt"] = incoming_meta["subagent_prompt"]
    for key in ("subagent_model", "subagent_effort"):
        if incoming_meta.get(key) and not existing_meta.get(key):
            existing_meta[key] = incoming_meta[key]
    receivers = incoming_meta.get("receiver_thread_ids") if isinstance(incoming_meta.get("receiver_thread_ids"), list) else []
    if receivers:
        rids = list(existing_meta.get("receiver_thread_ids") or [])
        for tid in receivers:
            if tid not in rids:
                rids.append(tid)
        existing_meta["receiver_thread_ids"] = rids
    if incoming_meta.get("subagent_states"):
        existing_meta["subagent_states"] = incoming_meta["subagent_states"]
    if incoming_meta.get("output"):
        existing_meta["output"] = incoming_meta["output"]
    if existing_call_id:
        existing_meta["tool_use_id"] = existing_call_id
        existing_meta["item_id"] = existing_call_id
    if failed:
        return "error"
    if is_completed and _are_subagent_states_settled(incoming_meta.get("subagent_states")):
        return "done"
    return None


def _merge_codex_completed_item_meta(
    existing_meta: Dict[str, Any],
    completed_meta: Dict[str, Any],
) -> Dict[str, Any]:
    merged = {**existing_meta, **completed_meta}
    existing_out = existing_meta.get("output")
    if completed_meta.get("output") == "" and isinstance(existing_out, str) and existing_out:
        merged["output"] = existing_out
    elif completed_meta.get("output") and not completed_meta.get("output_truncated"):
        merged.pop("output_truncated", None)
    prev_role = str(existing_meta.get("subagent_role") or "")
    if prev_role and prev_role not in ("Spawn", "Subagent") and merged.get("subagent_role") in ("Spawn", "Subagent"):
        merged["subagent_role"] = prev_role
    return merged


def _activity_for_codex_item_started(item: Dict[str, Any]) -> str:
    itype = str(item.get("type") or "")
    static = {
        "commandExecution": "Running a command",
        "fileChange": "Editing files",
        "webSearch": "Searching the web",
        "plan": "Drafting plan",
        "reasoning": "Thinking...",
        "contextCompaction": "Compacting context...",
    }
    if itype in static:
        return static[itype]
    if itype in ("mcpToolCall", "dynamicToolCall"):
        tool_name = str(item.get("tool") or item.get("name") or itype)
        return f"Calling {tool_name}"
    if itype == "collabAgentToolCall":
        tool_raw = str(item.get("tool") or "").strip()
        action_key = _COLLAB_ACTION_LABELS.get(tool_raw, (tool_raw.lower(), tool_raw))[0]
        if action_key == "wait":
            return "Waiting for subagents"
        if action_key == "spawn":
            return "Coordinating with subagents"
    return ""


def _child_op_for_codex_item_started(item: Dict[str, Any], content: str) -> str:
    itype = str(item.get("type") or "")
    if itype == "reasoning":
        return "Thinking..."
    if itype == "plan":
        return "Drafting plan"
    if itype == "agentMessage":
        return ""
    fallbacks = {
        "commandExecution": "Running command",
        "fileChange": "Editing files",
        "webSearch": "Searching the web",
        "mcpToolCall": "Calling tool",
        "dynamicToolCall": "Calling tool",
        "imageView": "Viewing image",
    }
    if content:
        return _compact_line(content, limit=72)
    return fallbacks.get(itype, "")


def _build_codex_input_items(
    text: str,
    attachments: Optional[List[Attachment]] = None,
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    if text:
        items.append({"type": "text", "text": text})
    for att in attachments or []:
        items.append({"type": "localImage", "path": att.disk_path})
    return items


def _parse_codex_token_usage(params: Dict[str, Any]) -> Tuple[Dict[str, Any], int, int]:
    tu = params.get("tokenUsage") if isinstance(params.get("tokenUsage"), dict) else params
    last_u = tu.get("last") if isinstance(tu.get("last"), dict) else {}
    total_u = tu.get("total") if isinstance(tu.get("total"), dict) else {}
    ctx_window = tu.get("modelContextWindow") or tu.get("contextWindow") or 0
    used_tokens = last_u.get("totalTokens")
    if used_tokens is None:
        used_tokens = total_u.get("totalTokens")
    if used_tokens is None:
        used_tokens = int(last_u.get("inputTokens") or 0) + int(last_u.get("outputTokens") or 0)
    usage_summary = dict(last_u) if last_u else (dict(total_u) if total_u else {})
    cw_int = int(ctx_window) if isinstance(ctx_window, (int, float)) and ctx_window > 0 else 0
    return usage_summary, int(used_tokens or 0), cw_int


def _classify_codex_approval_request(method: str, params: Dict[str, Any]) -> Tuple[str, str, bool, str]:
    if "commandExecution" in method:
        return "commandExecution", "Approve Command", True, ""
    if "fileChange" in method:
        return "fileChange", "Approve File Change", True, ""
    if "permissions" in method:
        return "permissions", "Approve Permissions", True, str(params.get("reason") or "")
    return method, f"Approve {method}", False, str(params.get("reason") or "")


def _format_codex_question_answers(matched: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "answers": {
            k: {
                "answers": (
                    [str(x) for x in v if x is not None and str(x)]
                    if isinstance(v, list)
                    else ([str(v)] if str(v) else [])
                )
            }
            for k, v in matched.items()
        }
    }


class _CodexSubagentRegistry:
    def __init__(self) -> None:
        self.thread_to_call_id: Dict[str, str] = {}
        self.call_to_msg_id: Dict[str, str] = {}

    def clear(self) -> None:
        self.thread_to_call_id.clear()
        self.call_to_msg_id.clear()

    def get_call_id(self, thread_id: str) -> str:
        return self.thread_to_call_id.get(thread_id, "")

    def get_msg_id(self, call_id: str) -> Optional[str]:
        return self.call_to_msg_id.get(call_id) if call_id else None

    def get_by_thread(self, thread_id: str) -> Tuple[str, Optional[str]]:
        call_id = self.thread_to_call_id.get(thread_id, "")
        return call_id, self.call_to_msg_id.get(call_id) if call_id else None

    def bind(self, call_id: str, msg_id: str, thread_id: str = "") -> None:
        if thread_id:
            self.thread_to_call_id[thread_id] = call_id
        self.call_to_msg_id[call_id] = msg_id

    def register_receivers(self, call_id: str, receivers: List[str]) -> None:
        for tid in receivers:
            self.thread_to_call_id.setdefault(tid, call_id)

    def resolve_existing_collab(
        self,
        scoped_id: str,
        receivers: List[str],
        in_live_items: bool,
    ) -> Tuple[str, str]:
        existing_call_id = ""
        existing_msg_id = ""
        for tid in receivers:
            cid = self.thread_to_call_id.get(tid)
            if cid and cid != scoped_id:
                mid = self.call_to_msg_id.get(cid)
                if mid:
                    existing_call_id, existing_msg_id = cid, mid
                    break
        if not existing_msg_id and not in_live_items:
            aliased_mid = self.call_to_msg_id.get(scoped_id)
            if aliased_mid:
                existing_msg_id = aliased_mid
                for tid in receivers:
                    cid = self.thread_to_call_id.get(tid)
                    if cid:
                        existing_call_id = cid
                        break
        if existing_msg_id and existing_call_id:
            self.register_receivers(existing_call_id, receivers)
            self.call_to_msg_id[scoped_id] = existing_msg_id
        return existing_call_id, existing_msg_id

    def unique_msg_ids(self) -> List[str]:
        return list(dict.fromkeys(self.call_to_msg_id.values()))
