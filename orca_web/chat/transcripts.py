from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from ..models import (
    CHAT_AGENT_TYPES,
    AgentType,
    NotFoundError,
    ValidationError,
    new_id,
    utc_now_iso,
)
from .codex_items import (
    _build_subagent_activity_card_meta,
    _extract_subagent_activity_fields,
    _is_codex_item_failed,
    _merge_collab_spawn_card_meta,
    _normalize_codex_rollout_item,
    _reduce_subagent_activity_update,
)
from .common import (
    _attach_truncated_output,
    _build_claude_tool_use_meta,
    _extract_claude_envelope_meta,
    _extract_text_blocks,
    _summarize_codex_item_data,
    derive_session_title,
)

_CODEX_INJECTED_USER_PREFIXES = (
    "<environment_context>",
    "<permissions instructions>",
    "<collaboration_mode>",
    "<AGENTS.md>",
    "# AGENTS.md instructions for ",
    "<skill>",
    "<user_instructions>",
    "<turn_aborted>",
)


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


def _extract_claude_user_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: List[str] = []
        for blk in content:
            if isinstance(blk, str) and blk.strip():
                parts.append(blk)
            elif isinstance(blk, dict) and blk.get("type") == "text":
                txt = blk.get("text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt)
        return "\n".join(parts).strip()
    return _extract_text_blocks(content).strip()


def _parse_claude_jsonl_meta(path: Path, target_cwd: str) -> Optional[Dict[str, Any]]:
    if path.parent.name == "subagents":
        return None
    matched_cwd: Optional[str] = None
    session_id = path.stem
    first_prompt = ""
    last_ts = ""
    msg_count = 0
    saw_event = False
    saw_message_event = False
    try:
        for obj in _iter_jsonl_dicts(path, max_lines=500):
            if not saw_event:
                saw_event = True
                if obj.get("isSidechain") is True:
                    return None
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
                if not saw_message_event:
                    saw_message_event = True
                    if obj.get("isSidechain") is True:
                        return None
                msg_count += 1
                if rec_type == "user" and not first_prompt:
                    msg_obj = obj.get("message")
                    raw = msg_obj.get("content") if isinstance(msg_obj, dict) else obj.get("content")
                    text = _extract_claude_user_text(raw)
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


def _is_codex_injected_user_text(text: str) -> bool:
    return text.lstrip().startswith(_CODEX_INJECTED_USER_PREFIXES)


def _extract_codex_user_response_text(content: Any) -> str:
    if isinstance(content, list):
        parts: List[str] = []
        for blk in content:
            txt = ""
            if isinstance(blk, str):
                txt = blk.strip()
            elif isinstance(blk, dict):
                raw = blk.get("text") or blk.get("content")
                if isinstance(raw, str):
                    txt = raw.strip()
            if txt and not _is_codex_injected_user_text(txt):
                parts.append(txt)
        return "\n".join(parts).strip()
    txt = _extract_text_blocks(content).strip()
    if not txt or _is_codex_injected_user_text(txt):
        return ""
    return txt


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
                        txt = _extract_codex_user_response_text(payload.get("content"))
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


def _collect_recent_jsonl(
    base_dir: Path,
    max_files: int = 120,
    *,
    skip_subagents: bool = False,
) -> List[Path]:
    if not base_dir.is_dir():
        return []
    found: List[Tuple[float, Path]] = []
    for root, dirnames, files in os.walk(base_dir):
        if skip_subagents:
            dirnames[:] = [d for d in dirnames if d != "subagents"]
        root_path = Path(root)
        if skip_subagents and "subagents" in root_path.relative_to(base_dir).parts:
            continue
        for fname in files:
            if not fname.endswith(".jsonl"):
                continue
            full = root_path / fname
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
        (home / ".claude" / "projects", _parse_claude_jsonl_meta, True),
        (home / ".codex" / "sessions", _parse_codex_jsonl_meta, False),
    )
    for base_dir, parser, skip_subagents in sources:
        for path in _collect_recent_jsonl(base_dir, skip_subagents=skip_subagents):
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
    parent_id, is_sidechain, uuid_str, base_meta = _extract_claude_envelope_meta(obj, msg_obj)
    if rec_type == "user":
        if isinstance(content, list):
            text_parts: List[str] = []
            for blk in content:
                if isinstance(blk, str):
                    if blk.strip():
                        text_parts.append(blk)
                elif isinstance(blk, dict):
                    btype = blk.get("type")
                    if btype == "tool_result":
                        tid = str(blk.get("tool_use_id") or "").strip()
                        is_err = bool(blk.get("is_error", False))
                        if tid:
                            for prev in reversed(messages):
                                if prev.get("kind") == "tool_use":
                                    pmeta = prev.get("metadata")
                                    if isinstance(pmeta, dict) and pmeta.get("tool_use_id") == tid:
                                        _attach_truncated_output(pmeta, _extract_text_blocks(blk.get("content")))
                                        pmeta["is_error"] = is_err
                                        if is_err:
                                            prev["status"] = "error"
                                        break
                    elif btype == "text":
                        txt = blk.get("text")
                        if isinstance(txt, str) and txt.strip():
                            text_parts.append(txt)
            if not is_sidechain:
                joined = "\n".join(text_parts).strip()
                if joined:
                    messages.append(
                        {"role": "user", "kind": "text", "content": joined, "metadata": dict(base_meta), "created_at": ts}
                    )
        elif not is_sidechain:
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
                if btype in ("thinking", "text"):
                    raw_val = str(blk.get(btype) or "")
                    if raw_val.strip():
                        messages.append(
                            {
                                "role": "assistant",
                                "kind": btype,
                                "content": raw_val,
                                "metadata": dict(base_meta),
                                "created_at": ts,
                            }
                        )
                elif btype == "tool_use":
                    tname = str(blk.get("name") or "tool")
                    tinput = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                    tid = blk.get("id")
                    clean_tid = tid.strip() if isinstance(tid, str) and tid.strip() else ""
                    summary, tmeta, _ = _build_claude_tool_use_meta(
                        clean_tid,
                        tname,
                        tinput,
                        worktree_path,
                        parent_id=parent_id,
                        uuid_str=uuid_str,
                        track_background=False,
                    )
                    messages.append(
                        {"role": "assistant", "kind": "tool_use", "content": summary, "metadata": tmeta, "created_at": ts}
                    )
        else:
            text = _extract_text_blocks(content).strip()
            if text:
                messages.append(
                    {"role": "assistant", "kind": "text", "content": text, "metadata": dict(base_meta), "created_at": ts}
                )


def _new_codex_transcript_state() -> Dict[str, Any]:
    return {
        "pending_turn_id": "",
        "last_user_msg": None,
        "last_user_source": "",
        "turn_item_assistant_texts": set(),
        "turn_response_assistant_texts": set(),
        "subagent_cards": {},
    }


def _append_codex_transcript_user(
    text: str,
    source: str,
    ts: str,
    messages: List[Dict[str, Any]],
    state: Dict[str, Any],
) -> None:
    if not text:
        return
    turn_id = state["pending_turn_id"]
    state["pending_turn_id"] = ""
    other_source = "response_item" if source == "event_msg" else "event_msg"
    last_user = state["last_user_msg"]
    if (
        last_user is not None
        and messages
        and messages[-1] is last_user
        and state["last_user_source"] == other_source
        and last_user["content"] == text
    ):
        if turn_id and not last_user["metadata"].get("turn_id"):
            last_user["metadata"]["turn_id"] = turn_id
        state["last_user_source"] = "both"
        return
    state["turn_item_assistant_texts"].clear()
    state["turn_response_assistant_texts"].clear()
    meta: Dict[str, Any] = {"turn_id": turn_id} if turn_id else {}
    msg = {"role": "user", "kind": "text", "content": text, "metadata": meta, "created_at": ts}
    messages.append(msg)
    state["last_user_msg"] = msg
    state["last_user_source"] = source


def _apply_codex_transcript_subagent_activity(
    item: Dict[str, Any],
    ts: str,
    worktree_path: str,
    messages: List[Dict[str, Any]],
    state: Dict[str, Any],
) -> None:
    fields = _extract_subagent_activity_fields(item)
    if fields is None:
        return
    agent_tid = fields["agent_tid"]
    sub_cards = state["subagent_cards"]
    if fields["act_lower"] in ("started", "interacted", "resumed"):
        if agent_tid and agent_tid in sub_cards:
            card = sub_cards[agent_tid]
            changed, next_status = _reduce_subagent_activity_update(
                card["metadata"],
                str(card.get("status") or ""),
                fields,
                always_running_on_start=False,
            )
            if changed and next_status:
                card["status"] = next_status
            return
        call_id = str(item.get("id") or f"subagent-{agent_tid or new_id()}")
        title, meta = _build_subagent_activity_card_meta(
            call_id,
            worktree_path,
            agent_tid=agent_tid,
            agent_path=fields["agent_path"],
            act_kind=fields["act_kind"],
            model=fields["model"],
            effort=fields["effort"],
        )
        card = {
            "role": "assistant",
            "kind": "tool_use",
            "content": title,
            "metadata": meta,
            "status": "running",
            "created_at": ts,
        }
        messages.append(card)
        if agent_tid:
            sub_cards[agent_tid] = card
        state["last_user_msg"] = None
        return
    if agent_tid and agent_tid in sub_cards:
        card = sub_cards[agent_tid]
        changed, next_status = _reduce_subagent_activity_update(
            card["metadata"],
            str(card.get("status") or ""),
            fields,
        )
        if changed and next_status:
            card["status"] = next_status


def _parse_codex_transcript_entry(
    obj: Dict[str, Any],
    ts: str,
    messages: List[Dict[str, Any]],
    worktree_path: str = "",
    state: Optional[Dict[str, Any]] = None,
) -> None:
    if state is None:
        state = _new_codex_transcript_state()
    rec_type = obj.get("type")
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
    if rec_type == "event_msg":
        ev_type = str(payload.get("type") or "")
        if ev_type == "task_started":
            turn_id = str(payload.get("turn_id") or payload.get("turnId") or "").strip()
            state["turn_item_assistant_texts"].clear()
            state["turn_response_assistant_texts"].clear()
            if turn_id:
                last_user = state["last_user_msg"]
                if (
                    last_user is not None
                    and messages
                    and messages[-1] is last_user
                    and not last_user["metadata"].get("turn_id")
                ):
                    last_user["metadata"]["turn_id"] = turn_id
                else:
                    state["pending_turn_id"] = turn_id
            return
        if ev_type == "user_message":
            text = str(payload.get("message") or payload.get("text") or "").strip()
            _append_codex_transcript_user(text, "event_msg", ts, messages, state)
            return
        if ev_type == "item_completed":
            raw_item = payload.get("item")
            if not isinstance(raw_item, dict):
                return
            item = _normalize_codex_rollout_item(raw_item)
            itype = str(item.get("type") or "")
            if itype in ("userMessage", "contextCompaction"):
                return
            if itype == "subAgentActivity":
                _apply_codex_transcript_subagent_activity(item, ts, worktree_path, messages, state)
                return
            item_id = str(item.get("id") or new_id())
            kind, content, meta = _summarize_codex_item_data(
                item,
                cwd=worktree_path,
                item_id=item_id,
                allow_empty_text=False,
                is_completed=True,
            )
            if kind == "skip":
                return
            if itype == "agentMessage":
                cleaned_text = content.strip()
                if not cleaned_text or cleaned_text in state["turn_response_assistant_texts"]:
                    return
                state["turn_item_assistant_texts"].add(cleaned_text)
                messages.append(
                    {
                        "role": "assistant",
                        "kind": "text",
                        "content": cleaned_text,
                        "metadata": {},
                        "status": "done",
                        "created_at": ts,
                    }
                )
                state["last_user_msg"] = None
                return
            failed = _is_codex_item_failed(item, meta)
            status = "error" if failed else "done"
            if itype == "collabAgentToolCall" and meta.get("is_subagent"):
                receivers = meta.get("receiver_thread_ids") or []
                sub_cards = state["subagent_cards"]
                existing_card = next((sub_cards[r] for r in receivers if r in sub_cards), None)
                if existing_card is not None:
                    next_status = _merge_collab_spawn_card_meta(
                        existing_card["metadata"],
                        meta,
                        is_completed=False,
                        failed=failed,
                    )
                    if next_status:
                        existing_card["status"] = next_status
                    return
                card = {
                    "role": "assistant",
                    "kind": kind,
                    "content": content,
                    "metadata": meta,
                    "status": status,
                    "created_at": ts,
                }
                messages.append(card)
                for tid in receivers:
                    sub_cards[tid] = card
                state["last_user_msg"] = None
                return
            messages.append(
                {
                    "role": "assistant",
                    "kind": kind,
                    "content": content,
                    "metadata": meta,
                    "status": status,
                    "created_at": ts,
                }
            )
            state["last_user_msg"] = None
    elif rec_type == "response_item":
        role = payload.get("role")
        if role == "user":
            text = _extract_codex_user_response_text(payload.get("content"))
            _append_codex_transcript_user(text, "response_item", ts, messages, state)
        elif role == "assistant":
            text = _extract_text_blocks(payload.get("content")).strip()
            if not text or text in state["turn_item_assistant_texts"]:
                return
            state["turn_response_assistant_texts"].add(text)
            messages.append({"role": "assistant", "kind": "text", "content": text, "metadata": {}, "created_at": ts})
            state["last_user_msg"] = None


def load_native_transcript(
    agent_type: str,
    provider_session_id: str,
    worktree_path: str,
) -> Tuple[str, List[Dict[str, Any]]]:
    if agent_type not in CHAT_AGENT_TYPES:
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
    for path in _collect_recent_jsonl(base_dir, max_files=200, skip_subagents=is_claude):
        meta = parser(path, target_cwd)
        if meta is not None and meta["provider_session_id"] == provider_session_id:
            matched_path = path
            matched_title = meta["title"]
            break
    if matched_path is None:
        raise NotFoundError(f"Native {agent_type} session not found for this worktree: {provider_session_id}")

    messages: List[Dict[str, Any]] = []
    codex_state = _new_codex_transcript_state()
    try:
        for obj in _iter_jsonl_dicts(matched_path):
            ts = str(obj.get("timestamp") or utc_now_iso())
            if is_claude:
                _parse_claude_transcript_entry(obj, ts, worktree_path, messages)
            else:
                _parse_codex_transcript_entry(obj, ts, messages, worktree_path=worktree_path, state=codex_state)
    except OSError as exc:
        raise ValidationError(f"Failed reading native session transcript: {exc}") from exc

    if not is_claude:
        for card in codex_state["subagent_cards"].values():
            if card.get("status") == "running":
                card["status"] = "done"

    return matched_title, messages
