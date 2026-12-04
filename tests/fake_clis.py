from __future__ import annotations

from pathlib import Path
import textwrap
from typing import Optional

from tests.helpers import write_executable


def write_claude_script(
    bin_dir: Path,
    body: str,
    *,
    name: str = "claude",
    version: str = "2.1.302 (Claude Code)",
    log_file: Optional[Path] = None,
    extra_imports: str = "",
    handle_version: bool = True,
    handle_help: bool = False,
) -> Path:
    imports = "import json, os, sys"
    if extra_imports:
        imports = f"{imports}, {extra_imports}"
    parts = [
        "#!/usr/bin/python3",
        imports,
        "args = sys.argv[1:]",
    ]
    if log_file is not None:
        parts.extend([
            f"LOG = {str(log_file)!r}",
            "def record(entry):",
            '    with open(LOG, "a", encoding="utf-8") as fh:',
            '        fh.write(json.dumps(entry) + "\\n")',
        ])
    else:
        parts.append("def record(entry):\n    pass")
    parts.extend([
        "def emit(obj):",
        '    sys.stdout.write(json.dumps(obj) + "\\n")',
        "    sys.stdout.flush()",
        "def iter_stdin():",
        "    for raw in sys.stdin:",
        "        raw = raw.strip()",
        "        if raw:",
        "            yield json.loads(raw)",
        "def reply_init(msg, models=None, commands=None):",
        "    payload = {}",
        "    if models is not None:",
        '        payload["models"] = models',
        "    if commands is not None:",
        '        payload["commands"] = commands',
        '    emit({"type": "control_response", "subtype": "success", "response": {"subtype": "success", "request_id": msg.get("request_id", ""), "response": payload}})',
        "def user_text(msg):",
        '    raw_content = (msg.get("message") or {}).get("content", "")',
        "    if isinstance(raw_content, list):",
        '        return " ".join(b.get("text", "") for b in raw_content if isinstance(b, dict) and b.get("type") == "text")',
        "    return str(raw_content)",
    ])
    if handle_version:
        parts.extend([
            'if args == ["--version"]:',
            f"    print({version!r}, flush=True)",
            "    sys.exit(0)",
        ])
    if handle_help:
        parts.extend([
            'if args == ["--help"]:',
            '    print("--input-format stream-json --output-format stream-json --permission-prompt-tool", flush=True)',
            "    sys.exit(0)",
        ])
    parts.append(textwrap.dedent(body).lstrip("\n"))
    target = bin_dir / name
    write_executable(target, "\n".join(parts) + "\n")
    return target


def write_codex_script(
    bin_dir: Path,
    body: str,
    *,
    name: str = "codex",
    version: str = "codex-cli 0.180.0",
    log_file: Optional[Path] = None,
    extra_imports: str = "",
    handle_version: bool = True,
    app_server_help: bool = True,
    require_app_server: bool = False,
) -> Path:
    imports = "import json, os, sys"
    if extra_imports:
        imports = f"{imports}, {extra_imports}"
    parts = [
        "#!/usr/bin/python3",
        imports,
        "args = sys.argv[1:]",
    ]
    if log_file is not None:
        parts.extend([
            f"LOG = {str(log_file)!r}",
            "def record(entry):",
            '    with open(LOG, "a", encoding="utf-8") as fh:',
            '        fh.write(json.dumps(entry) + "\\n")',
        ])
    else:
        parts.append("def record(entry):\n    pass")
    parts.extend([
        "def emit(obj):",
        '    sys.stdout.write(json.dumps(obj) + "\\n")',
        "    sys.stdout.flush()",
        "def iter_stdin():",
        "    for raw in sys.stdin:",
        "        raw = raw.strip()",
        "        if raw:",
        "            yield json.loads(raw)",
        "def rpc_ok(rpc_id, result):",
        '    emit({"jsonrpc": "2.0", "id": rpc_id, "result": result})',
        "def rpc_err(rpc_id, code, message):",
        '    emit({"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}})',
        "def rpc_ev(method, params):",
        '    emit({"jsonrpc": "2.0", "method": method, "params": params})',
        "def prompt_text(params, sep=' '):",
        '    return sep.join(str(it.get("text") or "") for it in (params.get("input") or []) if isinstance(it, dict) and it.get("type") == "text")',
    ])
    if handle_version:
        parts.extend([
            'if args == ["--version"]:',
            f"    print({version!r}, flush=True)",
            "    sys.exit(0)",
        ])
    if app_server_help:
        parts.extend([
            'if args == ["app-server", "--help"]:',
            '    print("Usage: codex app-server", flush=True)',
            "    sys.exit(0)",
        ])
    if require_app_server:
        parts.extend([
            'if args != ["app-server"]:',
            "    sys.exit(1)",
        ])
    parts.append(textwrap.dedent(body).lstrip("\n"))
    target = bin_dir / name
    write_executable(target, "\n".join(parts) + "\n")
    return target


def create_simple_claude(
    bin_dir: Path,
    *,
    session_id: str = "cl_simple_1",
    reply_text: str = "ok",
    handle_help: bool = False,
) -> Path:
    return write_claude_script(
        bin_dir,
        f"""
        for obj in iter_stdin():
            if obj.get("type") == "user":
                emit({{"type": "assistant", "message": {{"role": "assistant", "content": [{{"type": "text", "text": {reply_text!r}}}]}}}})
                emit({{"type": "result", "subtype": "success", "is_error": False, "session_id": {session_id!r}}})
        """,
        handle_help=handle_help,
    )


def create_mock_claude(bin_dir: Path, log_file: Path) -> Path:
    return write_claude_script(
        bin_dir,
        """
        record({
            "kind": "spawn",
            "argv": args,
            "CLAUDECODE": os.environ.get("CLAUDECODE"),
            "TMUX": os.environ.get("TMUX"),
            "TMUX_PANE": os.environ.get("TMUX_PANE"),
            "ANTHROPIC_BASE_URL": os.environ.get("ANTHROPIC_BASE_URL"),
            "ANTHROPIC_AUTH_TOKEN": os.environ.get("ANTHROPIC_AUTH_TOKEN"),
        })

        if "--resume" in args and "--input-format" not in args:
            import select
            idx = args.index("--resume")
            sid = args[idx + 1] if idx + 1 < len(args) else ""
            print(f"CLAUDE_RESUMED:{sid}", flush=True)
            select.select([sys.stdin], [], [], 5.0)
            sys.exit(0)

        session_id = "claude_sess_98765"
        if "--resume" in args:
            idx = args.index("--resume")
            if idx + 1 < len(args):
                session_id = args[idx + 1]

        emit({
            "type": "system",
            "subtype": "init",
            "session_id": session_id,
            "model": "claude-sonnet-4-6",
        })

        turn_num = 0
        for msg in iter_stdin():
            record({"kind": "stdin", "msg": msg})
            mtype = msg.get("type")
            if mtype == "control_request":
                req = msg.get("request") or {}
                if req.get("subtype") == "initialize":
                    reply_init(msg, models=[], commands=[])
                elif req.get("subtype") == "interrupt":
                    emit({
                        "type": "result",
                        "subtype": "interrupted",
                        "is_error": False,
                        "duration_ms": 50,
                        "session_id": session_id,
                    })
                continue
            if mtype != "user":
                continue

            turn_num += 1
            utext = user_text(msg)

            emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}})
            emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Inspecting workspace..."}}})
            emit({"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}})

            emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}}})
            emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Working on: "}}})
            emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": utext}}})
            emit({"type": "stream_event", "event": {"type": "content_block_stop", "index": 1}})

            if "STEER_WAIT" in utext:
                for steer_obj in iter_stdin():
                    record({"kind": "steer_stdin", "msg": steer_obj})
                    if steer_obj.get("type") == "control_request" and (steer_obj.get("request") or {}).get("subtype") == "interrupt":
                        emit({
                            "type": "result",
                            "subtype": "interrupted",
                            "is_error": False,
                            "duration_ms": 40,
                            "session_id": session_id,
                        })
                        break
                    if steer_obj.get("type") == "user":
                        steer_text = user_text(steer_obj)
                        emit({
                            "type": "assistant",
                            "uuid": f"asst_uuid_{turn_num}",
                            "message": {
                                "role": "assistant",
                                "content": [{"type": "text", "text": "Steered: " + steer_text}],
                            },
                        })
                        emit({
                            "type": "result",
                            "subtype": "success",
                            "is_error": False,
                            "duration_ms": 180,
                            "total_cost_usd": 0.0021,
                            "usage": {"input_tokens": 90, "output_tokens": 30},
                            "session_id": session_id,
                        })
                        break
                continue

            if turn_num == 1 and "NEED_APPROVAL" in utext:
                emit({
                    "type": "assistant",
                    "uuid": f"asst_uuid_{turn_num}_pre",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "Inspecting workspace..."},
                            {"type": "text", "text": "Working on: " + utext},
                            {"type": "tool_use", "id": "toolu_01", "name": "Edit", "input": {"file_path": "app.py", "old_string": "line1", "new_string": "line1_v2"}},
                        ],
                    },
                })
                emit({
                    "type": "control_request",
                    "request_id": "req_edit_1",
                    "request": {
                        "subtype": "can_use_tool",
                        "tool_name": "Edit",
                        "input": {"file_path": "app.py", "old_string": "line1", "new_string": "line1_v2"},
                    },
                })
                for resp_obj in iter_stdin():
                    record({"kind": "approval_reply", "msg": resp_obj})
                    if resp_obj.get("type") == "control_response":
                        behavior = ((resp_obj.get("response") or {}).get("response") or {}).get("behavior")
                        emit({
                            "type": "user",
                            "message": {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "tool_result",
                                        "tool_use_id": "toolu_01",
                                        "is_error": behavior != "allow",
                                        "content": "Applied edit to app.py" if behavior == "allow" else "Edit denied",
                                    }
                                ],
                            },
                        })
                        break
                emit({
                    "type": "assistant",
                    "uuid": f"asst_uuid_{turn_num}",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Done editing app.py."}],
                    },
                })
            else:
                emit({
                    "type": "assistant",
                    "uuid": f"asst_uuid_{turn_num}",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "Inspecting workspace..."},
                            {"type": "text", "text": "Working on: " + utext},
                        ],
                    },
                })

            emit({
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "duration_ms": 210,
                "total_cost_usd": 0.0042,
                "usage": {"input_tokens": 120, "output_tokens": 45},
                "session_id": session_id,
            })
        """,
        log_file=log_file,
        extra_imports="time",
    )


def create_mock_codex_app_server(bin_dir: Path, log_file: Path) -> Path:
    return write_codex_script(
        bin_dir,
        """
        record({
            "kind": "spawn",
            "argv": args,
            "TMUX": os.environ.get("TMUX"),
            "TMUX_PANE": os.environ.get("TMUX_PANE"),
        })

        if args and args[0] == "resume":
            import select
            tid = args[1] if len(args) > 1 else ""
            print(f"CODEX_RESUMED:{tid}", flush=True)
            select.select([sys.stdin], [], [], 5.0)
            sys.exit(0)

        if args != ["app-server"]:
            sys.exit(1)

        thread_id = "thr_codex_01"
        turn_counter = 0

        for msg in iter_stdin():
            record({"kind": "rpc", "msg": msg})
            method = msg.get("method")
            rpc_id = msg.get("id")
            params = msg.get("params") or {}

            if method == "initialize":
                rpc_ok(rpc_id, {"serverInfo": {"name": "codex", "version": "0.172.0"}})
            elif method == "initialized":
                continue
            elif method == "model/list":
                rpc_ok(rpc_id, {"data": []})
            elif method == "thread/start":
                rpc_ok(rpc_id, {"thread": {"id": thread_id, "model": "gpt-5.4"}})
            elif method == "thread/resume":
                thread_id = params.get("threadId") or thread_id
                rpc_ok(rpc_id, {"thread": {"id": thread_id, "model": "gpt-5.4"}})
            elif method == "thread/revert":
                rpc_ok(rpc_id, {"ok": True, "beforeTurnId": params.get("beforeTurnId")})
            elif method == "turn/start":
                turn_counter += 1
                turn_id = f"turn_{turn_counter}"
                inp = params.get("input") or []
                utext = prompt_text(params)
                has_image = any(isinstance(item, dict) and item.get("type") == "localImage" for item in inp)
                rpc_ok(rpc_id, {"turn": {"id": turn_id}})
                rpc_ev("turn/started", {"turn": {"id": turn_id}})

                if "LONG_WAIT" in utext or "STEER_WAIT" in utext:
                    rpc_ev("item/started", {"item": {"id": "it_long", "type": "agentMessage"}})
                    rpc_ev("item/agentMessage/delta", {"itemId": "it_long", "delta": "Running long task..."})
                    for next_msg in iter_stdin():
                        record({"kind": "rpc", "msg": next_msg})
                        if next_msg.get("method") == "turn/interrupt":
                            rpc_ok(next_msg.get("id"), {"ok": True})
                            rpc_ev("item/completed", {"item": {"id": "it_long", "type": "agentMessage", "text": "Running long task..."}})
                            rpc_ev("turn/completed", {"turn": {"id": turn_id, "status": "interrupted"}})
                            break
                        if next_msg.get("method") == "turn/steer":
                            steer_text = prompt_text(next_msg.get("params") or {})
                            rpc_ok(next_msg.get("id"), {"ok": True})
                            rpc_ev("item/agentMessage/delta", {"itemId": "it_long", "delta": " Steered: " + steer_text})
                            rpc_ev("item/completed", {"item": {"id": "it_long", "type": "agentMessage", "text": "Running long task... Steered: " + steer_text}})
                            rpc_ev("turn/completed", {"turn": {"id": turn_id, "status": "completed"}})
                            break
                    continue

                if "SIMPLE_REPLY" in utext or (has_image and not utext):
                    rpc_ev("item/started", {"item": {"id": f"it_s_{turn_counter}", "type": "agentMessage"}})
                    rpc_ev("item/completed", {"item": {"id": f"it_s_{turn_counter}", "type": "agentMessage", "text": "Reply: " + (utext or "image")}})
                    rpc_ev("turn/completed", {"turn": {"id": turn_id, "status": "completed"}})
                    continue

                rpc_ev("item/started", {"item": {"id": "it_r1", "type": "reasoning"}})
                rpc_ev("item/reasoning/summaryTextDelta", {"itemId": "it_r1", "delta": "Planning test run"})
                rpc_ev("item/completed", {"item": {"id": "it_r1", "type": "reasoning", "summary": "Planning test run"}})

                rpc_ev("item/started", {"item": {"id": "it_cmd1", "type": "commandExecution", "command": "pytest -q"}})
                emit({"jsonrpc": "2.0", "id": 77, "method": "item/commandExecution/requestApproval", "params": {"itemId": "it_cmd1", "command": "pytest -q", "reason": "Run unit tests"}})

                for reply in iter_stdin():
                    record({"kind": "approval_reply", "msg": reply})
                    if reply.get("id") == 77:
                        decision = (reply.get("result") or {}).get("decision")
                        rpc_ev("item/commandExecution/outputDelta", {"itemId": "it_cmd1", "delta": "3 passed\\n"})
                        rpc_ev(
                            "item/completed",
                            {
                                "item": {
                                    "id": "it_cmd1",
                                    "type": "commandExecution",
                                    "command": "pytest -q",
                                    "aggregatedOutput": "3 passed\\n",
                                    "exitCode": 0 if decision == "accept" else 1,
                                    "status": "completed" if decision == "accept" else "failed",
                                }
                            },
                        )
                        break

                rpc_ev("item/started", {"item": {"id": "it_a1", "type": "agentMessage"}})
                rpc_ev("item/agentMessage/delta", {"itemId": "it_a1", "delta": "All tests "})
                rpc_ev("item/agentMessage/delta", {"itemId": "it_a1", "delta": "passed!"})
                rpc_ev("item/completed", {"item": {"id": "it_a1", "type": "agentMessage", "text": "All tests passed!"}})
                rpc_ev("turn/completed", {"turn": {"id": turn_id, "status": "completed", "usage": {"input_tokens": 80, "output_tokens": 20}}})
        """,
        version="codex-cli 0.172.0",
        log_file=log_file,
        extra_imports="time",
    )


def create_mock_codex_exec_only(bin_dir: Path, log_file: Path) -> Path:
    return write_codex_script(
        bin_dir,
        """
        record({"argv": args})

        if args and args[0] == "app-server":
            sys.stderr.write("error: unrecognized subcommand 'app-server'\\n")
            sys.exit(2)

        if args and args[0] == "exec":
            prompt = sys.stdin.read().strip()
            is_resume = len(args) > 1 and args[1] == "resume"
            tid = args[3] if is_resume and len(args) > 3 else "thr_exec_fallback_99"
            for ev in (
                {"type": "thread.started", "thread_id": tid},
                {"type": "item.started", "item": {"id": "e1", "type": "agent_message", "text": ""}},
                {"type": "item.completed", "item": {"id": "e1", "type": "agent_message", "text": "Exec fallback reply: " + prompt}},
                {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 12}},
            ):
                emit(ev)
            sys.exit(0)

        sys.exit(1)
        """,
        version="codex-cli 0.140.0",
        log_file=log_file,
        app_server_help=False,
    )
