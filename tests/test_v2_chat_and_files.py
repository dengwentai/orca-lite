from __future__ import annotations

import atexit
import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from typing import Any, Dict, List, Optional, Tuple

from orca_web import __version__
from orca_web.chat import (
    ClaudeStreamAdapter,
    CodexAppServerAdapter,
    CodexExecAdapter,
    clear_cli_capability_cache,
    derive_session_title,
)
from orca_web.chat.common import (
    _BaseChatAdapter,
    _build_tool_metadata,
    _summarize_codex_item_data,
    _truncate_tool_output,
    build_orca_ctl_pointer,
    orca_ctl_skill_path,
)
from orca_web.chat.discovery import (
    _probe_claude_models,
    _probe_codex_models,
    discover_available_models,
    discover_native_sessions,
    discover_slash_commands,
    load_native_transcript,
)
from orca_web.models import ConflictError, PermissionMode, SessionStatus
from orca_web.server import OrcaApp, OrcaHTTPServer
from orca_web.store import Store

from tests.test_backend import RawWSClient, _init_git_repo


_EXEC_CACHE_DIR: Optional[Path] = None
_PY_LAUNCHER: Optional[Path] = None


def _get_exec_cache_dir() -> Path:
    global _EXEC_CACHE_DIR
    if _EXEC_CACHE_DIR is None or not _EXEC_CACHE_DIR.is_dir():
        _EXEC_CACHE_DIR = Path(tempfile.mkdtemp(prefix="orca_exec_cache_"))
        atexit.register(shutil.rmtree, _EXEC_CACHE_DIR, True)
    return _EXEC_CACHE_DIR


def _get_py_launcher() -> Path:
    global _PY_LAUNCHER
    if _PY_LAUNCHER is None or not _PY_LAUNCHER.is_file():
        launcher = _get_exec_cache_dir() / "py_launcher"
        launcher.write_text(
            "#!/usr/bin/python3\n"
            "import os, runpy, sys\n"
            "target = os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), '.' + os.path.basename(sys.argv[0]) + '.py')\n"
            "runpy.run_path(target, run_name='__main__')\n",
            encoding="utf-8",
        )
        os.chmod(launcher, 0o755)
        _PY_LAUNCHER = launcher
    return _PY_LAUNCHER


def _write_executable(path: Path, content: str) -> None:
    if content.startswith("#!/usr/bin/python3\n") or content.startswith("#!/usr/bin/env python3\n"):
        payload_path = path.with_name(f".{path.name}.py")
        payload_path.write_text(content, encoding="utf-8")
        if path.exists() or path.is_symlink():
            path.unlink()
        path.symlink_to(_get_py_launcher())
        return
    cache_dir = _get_exec_cache_dir()
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:24]
    cached = cache_dir / f"mock_{digest}"
    if not cached.exists():
        cached.write_text(content, encoding="utf-8")
        os.chmod(cached, 0o755)
    if path.exists() or path.is_symlink():
        path.unlink()
    path.symlink_to(cached)


def _create_mock_claude(bin_dir: Path, log_file: Path) -> Path:
    (bin_dir / ".claude.logpath").write_text(str(log_file), encoding="utf-8")
    script = f"""#!/usr/bin/python3
import json, os, sys, time

LOG = open(os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), ".claude.logpath"), encoding="utf-8").read().strip()
args = sys.argv[1:]

def record(entry):
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")

if args == ["--version"]:
    print("2.1.302 (Claude Code)", flush=True)
    sys.exit(0)

record({{
    "kind": "spawn",
    "argv": args,
    "CLAUDECODE": os.environ.get("CLAUDECODE"),
    "TMUX": os.environ.get("TMUX"),
    "TMUX_PANE": os.environ.get("TMUX_PANE"),
    "ANTHROPIC_BASE_URL": os.environ.get("ANTHROPIC_BASE_URL"),
    "ANTHROPIC_AUTH_TOKEN": os.environ.get("ANTHROPIC_AUTH_TOKEN"),
}})

if "--resume" in args and "--input-format" not in args:
    import select
    idx = args.index("--resume")
    sid = args[idx + 1] if idx + 1 < len(args) else ""
    print(f"CLAUDE_RESUMED:{{sid}}", flush=True)
    select.select([sys.stdin], [], [], 5.0)
    sys.exit(0)

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

session_id = "claude_sess_98765"
if "--resume" in args:
    idx = args.index("--resume")
    if idx + 1 < len(args):
        session_id = args[idx + 1]

emit({{
    "type": "system",
    "subtype": "init",
    "session_id": session_id,
    "model": "claude-sonnet-4-6",
}})

turn_num = 0
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    record({{"kind": "stdin", "msg": msg}})
    mtype = msg.get("type")
    if mtype == "control_request":
        req = msg.get("request") or {{}}
        if req.get("subtype") == "initialize":
            emit({{
                "type": "control_response",
                "subtype": "success",
                "response": {{
                    "subtype": "success",
                    "request_id": msg.get("request_id", ""),
                    "response": {{"models": [], "commands": []}},
                }},
            }})
        elif req.get("subtype") == "interrupt":
            emit({{
                "type": "result",
                "subtype": "interrupted",
                "is_error": False,
                "duration_ms": 50,
                "session_id": session_id,
            }})
        continue
    if mtype != "user":
        continue

    turn_num += 1
    raw_content = (msg.get("message") or {{}}).get("content", "")
    if isinstance(raw_content, list):
        user_text = " ".join(b.get("text", "") for b in raw_content if isinstance(b, dict) and b.get("type") == "text")
    else:
        user_text = str(raw_content)

    emit({{"type": "stream_event", "event": {{"type": "content_block_start", "index": 0, "content_block": {{"type": "thinking", "thinking": ""}}}}}})
    emit({{"type": "stream_event", "event": {{"type": "content_block_delta", "index": 0, "delta": {{"type": "thinking_delta", "thinking": "Inspecting workspace..."}}}}}})
    emit({{"type": "stream_event", "event": {{"type": "content_block_stop", "index": 0}}}})

    emit({{"type": "stream_event", "event": {{"type": "content_block_start", "index": 1, "content_block": {{"type": "text", "text": ""}}}}}})
    emit({{"type": "stream_event", "event": {{"type": "content_block_delta", "index": 1, "delta": {{"type": "text_delta", "text": "Working on: "}}}}}})
    emit({{"type": "stream_event", "event": {{"type": "content_block_delta", "index": 1, "delta": {{"type": "text_delta", "text": user_text}}}}}})
    emit({{"type": "stream_event", "event": {{"type": "content_block_stop", "index": 1}}}})

    if "STEER_WAIT" in user_text:
        for steer_raw in sys.stdin:
            steer_raw = steer_raw.strip()
            if not steer_raw:
                continue
            steer_obj = json.loads(steer_raw)
            record({{"kind": "steer_stdin", "msg": steer_obj}})
            if steer_obj.get("type") == "control_request" and (steer_obj.get("request") or {{}}).get("subtype") == "interrupt":
                emit({{
                    "type": "result",
                    "subtype": "interrupted",
                    "is_error": False,
                    "duration_ms": 40,
                    "session_id": session_id,
                }})
                break
            if steer_obj.get("type") == "user":
                raw_steer = (steer_obj.get("message") or {{}}).get("content", "")
                if isinstance(raw_steer, list):
                    steer_text = " ".join(b.get("text", "") for b in raw_steer if isinstance(b, dict) and b.get("type") == "text")
                else:
                    steer_text = str(raw_steer)
                emit({{
                    "type": "assistant",
                    "uuid": f"asst_uuid_{{turn_num}}",
                    "message": {{
                        "role": "assistant",
                        "content": [{{"type": "text", "text": "Steered: " + steer_text}}],
                    }},
                }})
                emit({{
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "duration_ms": 180,
                    "total_cost_usd": 0.0021,
                    "usage": {{"input_tokens": 90, "output_tokens": 30}},
                    "session_id": session_id,
                }})
                break
        continue

    if turn_num == 1 and "NEED_APPROVAL" in user_text:
        emit({{
            "type": "assistant",
            "uuid": f"asst_uuid_{{turn_num}}_pre",
            "message": {{
                "role": "assistant",
                "content": [
                    {{"type": "thinking", "thinking": "Inspecting workspace..."}},
                    {{"type": "text", "text": "Working on: " + user_text}},
                    {{"type": "tool_use", "id": "toolu_01", "name": "Edit", "input": {{"file_path": "app.py", "old_string": "line1", "new_string": "line1_v2"}}}},
                ],
            }},
        }})
        emit({{
            "type": "control_request",
            "request_id": "req_edit_1",
            "request": {{
                "subtype": "can_use_tool",
                "tool_name": "Edit",
                "input": {{"file_path": "app.py", "old_string": "line1", "new_string": "line1_v2"}},
            }},
        }})
        for resp_raw in sys.stdin:
            resp_raw = resp_raw.strip()
            if not resp_raw:
                continue
            resp_obj = json.loads(resp_raw)
            record({{"kind": "approval_reply", "msg": resp_obj}})
            if resp_obj.get("type") == "control_response":
                behavior = ((resp_obj.get("response") or {{}}).get("response") or {{}}).get("behavior")
                emit({{
                    "type": "user",
                    "message": {{
                        "role": "user",
                        "content": [
                            {{
                                "type": "tool_result",
                                "tool_use_id": "toolu_01",
                                "is_error": behavior != "allow",
                                "content": "Applied edit to app.py" if behavior == "allow" else "Edit denied",
                            }}
                        ],
                    }},
                }})
                break
        emit({{
            "type": "assistant",
            "uuid": f"asst_uuid_{{turn_num}}",
            "message": {{
                "role": "assistant",
                "content": [{{"type": "text", "text": "Done editing app.py."}}],
            }},
        }})
    else:
        emit({{
            "type": "assistant",
            "uuid": f"asst_uuid_{{turn_num}}",
            "message": {{
                "role": "assistant",
                "content": [
                    {{"type": "thinking", "thinking": "Inspecting workspace..."}},
                    {{"type": "text", "text": "Working on: " + user_text}},
                ],
            }},
        }})

    emit({{
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "duration_ms": 210,
        "total_cost_usd": 0.0042,
        "usage": {{"input_tokens": 120, "output_tokens": 45}},
        "session_id": session_id,
    }})
"""
    target = bin_dir / "claude"
    _write_executable(target, script)
    return target


def _create_mock_codex_app_server(bin_dir: Path, log_file: Path) -> Path:
    (bin_dir / ".codex.logpath").write_text(str(log_file), encoding="utf-8")
    script = f"""#!/usr/bin/python3
import json, os, sys, time

LOG = open(os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), ".codex.logpath"), encoding="utf-8").read().strip()
args = sys.argv[1:]

def record(entry):
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")

if args == ["--version"]:
    print("codex-cli 0.172.0", flush=True)
    sys.exit(0)

if args == ["app-server", "--help"]:
    print("Usage: codex app-server", flush=True)
    sys.exit(0)

record({{
    "kind": "spawn",
    "argv": args,
    "TMUX": os.environ.get("TMUX"),
    "TMUX_PANE": os.environ.get("TMUX_PANE"),
}})

if args and args[0] == "resume":
    import select
    tid = args[1] if len(args) > 1 else ""
    print(f"CODEX_RESUMED:{{tid}}", flush=True)
    select.select([sys.stdin], [], [], 5.0)
    sys.exit(0)

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

if args != ["app-server"]:
    sys.exit(1)

thread_id = "thr_codex_01"
turn_counter = 0

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    record({{"kind": "rpc", "msg": msg}})
    method = msg.get("method")
    rpc_id = msg.get("id")
    params = msg.get("params") or {{}}

    if method == "initialize":
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"serverInfo": {{"name": "codex", "version": "0.172.0"}}}}}})
    elif method == "initialized":
        continue
    elif method == "model/list":
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"data": []}}}})
    elif method == "thread/start":
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"thread": {{"id": thread_id, "model": "gpt-5.4"}}}}}})
    elif method == "thread/resume":
        thread_id = params.get("threadId") or thread_id
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"thread": {{"id": thread_id, "model": "gpt-5.4"}}}}}})
    elif method == "thread/revert":
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"ok": True, "beforeTurnId": params.get("beforeTurnId")}}}})
    elif method == "turn/start":
        turn_counter += 1
        turn_id = f"turn_{{turn_counter}}"
        inp = params.get("input") or []
        user_text = " ".join(item.get("text", "") for item in inp if isinstance(item, dict) and item.get("type") == "text")
        has_image = any(isinstance(item, dict) and item.get("type") == "localImage" for item in inp)
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"turn": {{"id": turn_id}}}}}})
        emit({{"jsonrpc": "2.0", "method": "turn/started", "params": {{"turn": {{"id": turn_id}}}}}})

        if "LONG_WAIT" in user_text or "STEER_WAIT" in user_text:
            emit({{"jsonrpc": "2.0", "method": "item/started", "params": {{"item": {{"id": "it_long", "type": "agentMessage"}}}}}})
            emit({{"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {{"itemId": "it_long", "delta": "Running long task..."}}}})
            for next_raw in sys.stdin:
                next_raw = next_raw.strip()
                if not next_raw:
                    continue
                next_msg = json.loads(next_raw)
                record({{"kind": "rpc", "msg": next_msg}})
                if next_msg.get("method") == "turn/interrupt":
                    emit({{"jsonrpc": "2.0", "id": next_msg.get("id"), "result": {{"ok": True}}}})
                    emit({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"item": {{"id": "it_long", "type": "agentMessage", "text": "Running long task..."}}}}}})
                    emit({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"turn": {{"id": turn_id, "status": "interrupted"}}}}}})
                    break
                if next_msg.get("method") == "turn/steer":
                    steer_inp = (next_msg.get("params") or {{}}).get("input") or []
                    steer_text = " ".join(item.get("text", "") for item in steer_inp if isinstance(item, dict) and item.get("type") == "text")
                    emit({{"jsonrpc": "2.0", "id": next_msg.get("id"), "result": {{"ok": True}}}})
                    emit({{"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {{"itemId": "it_long", "delta": " Steered: " + steer_text}}}})
                    emit({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"item": {{"id": "it_long", "type": "agentMessage", "text": "Running long task... Steered: " + steer_text}}}}}})
                    emit({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"turn": {{"id": turn_id, "status": "completed"}}}}}})
                    break
            continue

        if "SIMPLE_REPLY" in user_text or (has_image and not user_text):
            emit({{"jsonrpc": "2.0", "method": "item/started", "params": {{"item": {{"id": f"it_s_{{turn_counter}}", "type": "agentMessage"}}}}}})
            emit({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"item": {{"id": f"it_s_{{turn_counter}}", "type": "agentMessage", "text": "Reply: " + (user_text or "image")}}}}}})
            emit({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"turn": {{"id": turn_id, "status": "completed"}}}}}})
            continue

        emit({{"jsonrpc": "2.0", "method": "item/started", "params": {{"item": {{"id": "it_r1", "type": "reasoning"}}}}}})
        emit({{"jsonrpc": "2.0", "method": "item/reasoning/summaryTextDelta", "params": {{"itemId": "it_r1", "delta": "Planning test run"}}}})
        emit({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"item": {{"id": "it_r1", "type": "reasoning", "summary": "Planning test run"}}}}}})

        emit({{"jsonrpc": "2.0", "method": "item/started", "params": {{"item": {{"id": "it_cmd1", "type": "commandExecution", "command": "pytest -q"}}}}}})
        emit({{"jsonrpc": "2.0", "id": 77, "method": "item/commandExecution/requestApproval", "params": {{"itemId": "it_cmd1", "command": "pytest -q", "reason": "Run unit tests"}}}})

        for reply_raw in sys.stdin:
            reply_raw = reply_raw.strip()
            if not reply_raw:
                continue
            reply = json.loads(reply_raw)
            record({{"kind": "approval_reply", "msg": reply}})
            if reply.get("id") == 77:
                decision = (reply.get("result") or {{}}).get("decision")
                emit({{"jsonrpc": "2.0", "method": "item/commandExecution/outputDelta", "params": {{"itemId": "it_cmd1", "delta": "3 passed\\n"}}}})
                emit({{
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {{
                        "item": {{
                            "id": "it_cmd1",
                            "type": "commandExecution",
                            "command": "pytest -q",
                            "aggregatedOutput": "3 passed\\n",
                            "exitCode": 0 if decision == "accept" else 1,
                            "status": "completed" if decision == "accept" else "failed",
                        }}
                    }},
                }})
                break

        emit({{"jsonrpc": "2.0", "method": "item/started", "params": {{"item": {{"id": "it_a1", "type": "agentMessage"}}}}}})
        emit({{"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {{"itemId": "it_a1", "delta": "All tests "}}}})
        emit({{"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {{"itemId": "it_a1", "delta": "passed!"}}}})
        emit({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"item": {{"id": "it_a1", "type": "agentMessage", "text": "All tests passed!"}}}}}})
        emit({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"turn": {{"id": turn_id, "status": "completed", "usage": {{"input_tokens": 80, "output_tokens": 20}}}}}}}})
"""
    target = bin_dir / "codex"
    _write_executable(target, script)
    return target


def _create_mock_codex_exec_only(bin_dir: Path, log_file: Path) -> Path:
    (bin_dir / ".codex_exec.logpath").write_text(str(log_file), encoding="utf-8")
    script = f"""#!/usr/bin/python3
import json, os, sys

LOG = open(os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), ".codex_exec.logpath"), encoding="utf-8").read().strip()
args = sys.argv[1:]
with open(LOG, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": args}}) + "\\n")

if args == ["--version"]:
    print("codex-cli 0.140.0", flush=True)
    sys.exit(0)

if args and args[0] == "app-server":
    sys.stderr.write("error: unrecognized subcommand 'app-server'\\n")
    sys.exit(2)

if args and args[0] == "exec":
    prompt = sys.stdin.read().strip()
    is_resume = len(args) > 1 and args[1] == "resume"
    tid = args[3] if is_resume and len(args) > 3 else "thr_exec_fallback_99"
    for ev in (
        {{"type": "thread.started", "thread_id": tid}},
        {{"type": "item.started", "item": {{"id": "e1", "type": "agent_message", "text": ""}}}},
        {{"type": "item.completed", "item": {{"id": "e1", "type": "agent_message", "text": "Exec fallback reply: " + prompt}}}},
        {{"type": "turn.completed", "usage": {{"input_tokens": 10, "output_tokens": 12}}}},
    ):
        sys.stdout.write(json.dumps(ev) + "\\n")
        sys.stdout.flush()
    sys.exit(0)

sys.exit(1)
"""
    target = bin_dir / "codex"
    _write_executable(target, script)
    return target


class V2BackendTestBase(unittest.TestCase):
    auth_token = "v2-secret-token-5678"

    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="orca_v2_test_"))
        self.static_dir = self.tmp_dir / "static"
        self.static_dir.mkdir()
        (self.static_dir / "index.html").write_text("<html><body>Orca v2</body></html>", encoding="utf-8")
        self.repo_dir = self.tmp_dir / "demo-repo"
        _init_git_repo(self.repo_dir)

        self.fake_bin = self.tmp_dir / "fake_bin"
        self.fake_bin.mkdir()
        self.fake_home = self.tmp_dir / "fake_home"
        self.fake_home.mkdir()

        self._old_env = os.environ.copy()
        os.environ["PATH"] = f"{self.fake_bin}:{self._old_env.get('PATH', '')}"
        os.environ["HOME"] = str(self.fake_home)

        self.db_path = str(self.tmp_dir / "orca_v2.db")
        self.app = OrcaApp(
            db_path=self.db_path,
            static_dir=str(self.static_dir),
            auth_token=self.auth_token,
            auth_required=True,
            use_tmux=False,
            idle_threshold=0.5,
            quiet=True,
        )
        self.server = OrcaHTTPServer(("127.0.0.1", 0), self.app)
        self.host, self.port = self.server.server_address[:2]
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self.thread.start()

        status, _, reg = self.request("POST", "/api/repos", body={"path": str(self.repo_dir)})
        self.assertEqual(status, 201)
        self.repo_id = reg["repo"]["id"]
        self.wt_id = reg["repo"]["worktrees"][0]["id"]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.app.close()
        self.thread.join(timeout=3.0)
        os.environ.clear()
        os.environ.update(self._old_env)
        clear_cli_capability_cache()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def request(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        auth: bool = True,
    ) -> Tuple[int, Dict[str, str], Any]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
        req_headers = dict(headers or {})
        if auth and "X-Orca-Token" not in req_headers:
            req_headers["X-Orca-Token"] = self.auth_token
        raw_body: Optional[bytes] = None
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        conn.request(method, path, body=raw_body, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        ctype = resp_headers.get("content-type", "")
        parsed = json.loads(data.decode("utf-8")) if "application/json" in ctype else data.decode("utf-8", errors="replace")
        return resp.status, resp_headers, parsed

    def request_bytes(
        self,
        method: str,
        path: str,
        headers: Optional[Dict[str, str]] = None,
        auth: bool = True,
    ) -> Tuple[int, Dict[str, str], bytes]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
        req_headers = dict(headers or {})
        if auth and "X-Orca-Token" not in req_headers:
            req_headers["X-Orca-Token"] = self.auth_token
        conn.request(method, path, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, resp_headers, data

    def drain_until(
        self,
        ws: RawWSClient,
        predicate: Any,
        timeout: float = 6.0,
    ) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = max(0.05, min(0.5, deadline - time.monotonic()))
            try:
                msg = ws.recv_json(timeout=remaining)
            except socket.timeout:
                continue
            events.append(msg)
            if predicate(msg, events):
                break
        return events


class TestV2ClaudeChat(V2BackendTestBase):
    def test_claude_stream_json_approval_rename_and_reconnect(self) -> None:
        log_file = self.tmp_dir / "claude_log.jsonl"
        _create_mock_claude(self.fake_bin, log_file)
        os.environ["CLAUDECODE"] = "1"
        os.environ["TMUX"] = "/tmp/tmux-1000/default,99,0"
        os.environ["TMUX_PANE"] = "%5"
        os.environ["ANTHROPIC_BASE_URL"] = "https://gateway.corp/anthropic"
        os.environ["ANTHROPIC_AUTH_TOKEN"] = "corp-anthropic-tok"

        status, _, health = self.request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["version"], __version__)
        self.assertTrue(health["cli_capabilities"]["claude"]["available"])
        self.assertTrue(health["cli_capabilities"]["claude"]["stream_json"])
        self.assertIn("2.1.302", health["cli_capabilities"]["claude"]["version"])

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude", "permission_mode": "read_only"},
        )
        self.assertEqual(status, 201)
        sess = created["session"]
        sid = sess["id"]
        self.assertEqual(sess["mode"], "chat")
        self.assertEqual(sess["title_source"], "default")
        self.assertEqual(sess["permission_mode"], "read_only")

        other_port = self.port + 1 if self.port < 65000 else self.port - 1
        ws_bad = RawWSClient(
            self.host,
            self.port,
            f"/ws/chat/{sid}?token={self.auth_token}",
            headers={"Origin": f"http://127.0.0.1:{other_port}"},
        )
        self.assertEqual(ws_bad.status_code, 403)
        ws_bad.close()

        ws_events = RawWSClient(self.host, self.port, f"/ws/events?token={self.auth_token}")
        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        self.assertEqual(ws_chat.status_code, 101)
        try:
            snap = ws_chat.recv_json(timeout=3.0)
            self.assertEqual(snap["type"], "snapshot")
            self.assertEqual(snap["messages"], [])
            self.assertEqual(snap["pending_approvals"], [])

            prompt_text = "@app.py Fix login validation NEED_APPROVAL"
            status, _, sent = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": prompt_text},
            )
            self.assertEqual(status, 202)
            self.assertEqual(sent["session"]["title"], "Fix login validation NEED_APPROVAL")
            self.assertEqual(sent["session"]["title_source"], "auto")

            events_before_approval = self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "needs_input",
                timeout=6.0,
            )
            approval_evs = [e for e in events_before_approval if e.get("type") == "approval_request"]
            self.assertEqual(len(approval_evs), 1)
            approval = approval_evs[0]["approval"]
            self.assertEqual(approval["request_id"], "req_edit_1")
            self.assertEqual(approval["tool_name"], "Edit")
            self.assertIn("app.py", approval["summary"])

            delta_evs = [e for e in events_before_approval if e.get("type") == "message_delta"]
            self.assertTrue(any("Working on:" in e["delta"] for e in delta_evs))

            status, _, msg_state = self.request("GET", f"/api/sessions/{sid}/messages")
            self.assertEqual(status, 200)
            self.assertEqual(len(msg_state["pending_approvals"]), 1)
            self.assertEqual(msg_state["session"]["provider_session_id"], "claude_sess_98765")
            self.assertEqual(msg_state["session"]["model"], "")
            self.assertEqual(msg_state["session"]["resolved_model"], "claude-sonnet-4-6")

            status, _, appr_resp = self.request(
                "POST",
                f"/api/sessions/{sid}/approvals/req_edit_1",
                body={"decision": "allow"},
            )
            self.assertEqual(status, 200)
            self.assertTrue(appr_resp["ok"])

            events_after = self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )
            self.assertTrue(
                any(e.get("type") == "approval_resolved" and e.get("decision") == "allow" for e in events_after)
            )
            self.assertTrue(
                any(
                    e.get("type") == "message_added" and e["message"]["kind"] == "turn_summary"
                    for e in events_after
                )
            )

            log_entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            spawn = next(
                e
                for e in log_entries
                if e["kind"] == "spawn" and "--include-partial-messages" in e["argv"]
            )
            self.assertIsNone(spawn["CLAUDECODE"])
            self.assertIsNone(spawn["TMUX"])
            self.assertIsNone(spawn["TMUX_PANE"])
            self.assertEqual(spawn["ANTHROPIC_BASE_URL"], "https://gateway.corp/anthropic")
            self.assertEqual(spawn["ANTHROPIC_AUTH_TOKEN"], "corp-anthropic-tok")
            self.assertIn("--permission-prompt-tool", spawn["argv"])
            self.assertIn("stdio", spawn["argv"])

            stdin_user = next(
                e for e in log_entries if e["kind"] == "stdin" and e["msg"].get("type") == "user"
            )
            self.assertEqual(stdin_user["msg"]["message"]["content"], prompt_text)

            appr_log = next(e for e in log_entries if e["kind"] == "approval_reply")
            self.assertEqual(appr_log["msg"]["type"], "control_response")
            self.assertEqual(appr_log["msg"]["response"]["request_id"], "req_edit_1")
            self.assertEqual(appr_log["msg"]["response"]["response"]["behavior"], "allow")

            ws_reconnect = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
            try:
                snap2 = ws_reconnect.recv_json(timeout=3.0)
                self.assertEqual(snap2["type"], "snapshot")
                self.assertEqual(snap2["pending_approvals"], [])
                kinds = [m["kind"] for m in snap2["messages"]]
                self.assertIn("thinking", kinds)
                self.assertIn("tool_use", kinds)
                self.assertIn("turn_summary", kinds)
                tool_msg = next(m for m in snap2["messages"] if m["kind"] == "tool_use")
                self.assertEqual(tool_msg["status"], "done")
                self.assertEqual(tool_msg["metadata"]["output"], "Applied edit to app.py")
            finally:
                ws_reconnect.close()

            status, _, renamed = self.request(
                "PATCH",
                f"/api/sessions/{sid}",
                body={"title": "Auth Validation Refactor"},
            )
            self.assertEqual(status, 200)
            self.assertEqual(renamed["session"]["title"], "Auth Validation Refactor")
            self.assertEqual(renamed["session"]["title_source"], "user")

            event_list = self.drain_until(
                ws_events,
                lambda msg, _: msg.get("type") == "session_updated" and msg["session"]["title"] == "Auth Validation Refactor",
                timeout=3.0,
            )
            self.assertTrue(any(e.get("type") == "session_updated" for e in event_list))

            ws_chat.send_json({"type": "send", "text": "Follow-up prompt should keep manual title"})
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )
            _, _, after_followup = self.request("GET", f"/api/sessions/{sid}/messages")
            self.assertEqual(after_followup["session"]["title"], "Auth Validation Refactor")
            self.assertEqual(after_followup["session"]["title_source"], "user")

            status, _, _ = self.request("POST", f"/api/sessions/{sid}/handoff-terminal")
            self.assertEqual(status, 404)
        finally:
            ws_chat.close()
            ws_events.close()
            self.request("DELETE", f"/api/sessions/{sid}")


class TestV2CodexAppServerAndFallback(V2BackendTestBase):
    def test_codex_app_server_streaming_approval_and_interrupt(self) -> None:
        log_file = self.tmp_dir / "codex_log.jsonl"
        _create_mock_claude(self.fake_bin, self.tmp_dir / "unused_claude_log.jsonl")
        _create_mock_codex_app_server(self.fake_bin, log_file)
        os.environ["TMUX"] = "/tmp/tmux-1000/default,11,0"
        os.environ["TMUX_PANE"] = "%2"

        status, _, health = self.request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(health["cli_capabilities"]["codex"]["available"])
        self.assertTrue(health["cli_capabilities"]["codex"]["app_server"])

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "codex", "permission_mode": "read_only"},
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]
        self.assertEqual(created["session"]["mode"], "chat")

        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            snap = ws_chat.recv_json(timeout=3.0)
            self.assertEqual(snap["type"], "snapshot")

            ws_chat.send_json({"type": "send", "text": "Run the test suite"})
            evs = self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "needs_input",
                timeout=6.0,
            )
            appr = next(e["approval"] for e in evs if e.get("type") == "approval_request")
            self.assertEqual(appr["tool_name"], "commandExecution")
            self.assertIn("pytest -q", appr["summary"])

            ws_chat.send_json(
                {
                    "type": "approval",
                    "request_id": appr["request_id"],
                    "decision": "allow",
                }
            )
            after_evs = self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )
            self.assertTrue(any(e.get("type") == "message_delta" and "All tests" in e["delta"] for e in after_evs))

            _, _, state = self.request("GET", f"/api/sessions/{sid}/messages")
            self.assertEqual(state["session"]["provider_session_id"], "thr_codex_01")
            self.assertEqual(state["session"]["model"], "")
            self.assertEqual(state["session"]["resolved_model"], "gpt-5.4")
            texts = [m["content"] for m in state["messages"] if m["role"] == "assistant" and m["kind"] == "text"]
            self.assertIn("All tests passed!", texts)
            tool_msg = next(m for m in state["messages"] if m["kind"] == "tool_use")
            self.assertEqual(tool_msg["status"], "done")
            self.assertIn("3 passed", tool_msg["metadata"]["output"])

            ws_chat.send_json({"type": "send", "text": "LONG_WAIT compute"})
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "message_delta" and "Running long task" in msg["delta"],
                timeout=5.0,
            )
            status, _, intr = self.request("POST", f"/api/sessions/{sid}/interrupt")
            self.assertEqual(status, 200)
            self.assertTrue(intr["ok"])
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=5.0,
            )

            log_entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            spawn = next(e for e in log_entries if e["kind"] == "spawn")
            self.assertIsNone(spawn["TMUX"])
            self.assertIsNone(spawn["TMUX_PANE"])
            appr_reply = next(e for e in log_entries if e["kind"] == "approval_reply")
            self.assertEqual(appr_reply["msg"]["id"], 77)
            self.assertEqual(appr_reply["msg"]["result"]["decision"], "accept")
            self.assertTrue(
                any(e["kind"] == "rpc" and e["msg"].get("method") == "turn/interrupt" for e in log_entries)
            )
        finally:
            ws_chat.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_codex_exec_json_automatic_fallback(self) -> None:
        log_file = self.tmp_dir / "codex_exec_log.jsonl"
        _create_mock_codex_exec_only(self.fake_bin, log_file)

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "codex"},
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws_chat.recv_json(timeout=3.0)
            status, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "Explain app.py"},
            )
            self.assertEqual(status, 202)
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )

            _, _, state = self.request("GET", f"/api/sessions/{sid}/messages")
            self.assertEqual(state["session"]["provider_session_id"], "thr_exec_fallback_99")
            assistant_texts = [m["content"] for m in state["messages"] if m["role"] == "assistant" and m["kind"] == "text"]
            self.assertIn("Exec fallback reply: Explain app.py", assistant_texts)

            status, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "Second turn"},
            )
            self.assertEqual(status, 202)
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )
            calls = [json.loads(line)["argv"] for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            self.assertTrue(any(argv[:2] == ["exec", "--json"] for argv in calls))
            self.assertTrue(any(argv[:3] == ["exec", "resume", "--json"] and "thr_exec_fallback_99" in argv for argv in calls))
        finally:
            ws_chat.close()
            self.request("DELETE", f"/api/sessions/{sid}")


class TestV2NativeDiscoveryFilesAndMigration(V2BackendTestBase):
    def test_native_session_discovery_and_import(self) -> None:
        claude_dir = self.fake_home / ".claude" / "projects" / "demo-proj"
        claude_dir.mkdir(parents=True)
        (claude_dir / "cl_native_1.jsonl").write_text(
            "not-valid-json\n"
            + json.dumps(
                {
                    "type": "user",
                    "uuid": "cl_imp_user_1",
                    "cwd": str(self.repo_dir),
                    "sessionId": "cl_native_1",
                    "timestamp": "2026-11-30T10:00:00Z",
                    "message": {"role": "user", "content": "Refactor database layer"},
                }
            )
            + "\n"
            + json.dumps(
                {
                    "type": "assistant",
                    "uuid": "cl_imp_asst_1",
                    "cwd": str(self.repo_dir),
                    "sessionId": "cl_native_1",
                    "timestamp": "2026-11-30T10:00:05Z",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Refactored store.py cleanly."}],
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (claude_dir / "cl_other_dir.jsonl").write_text(
            json.dumps(
                {
                    "type": "user",
                    "cwd": "/tmp/some-other-repo",
                    "sessionId": "cl_other_dir",
                    "timestamp": "2026-11-30T11:00:00Z",
                    "message": {"role": "user", "content": "Unrelated"},
                }
            )
            + "\n",
            encoding="utf-8",
        )

        codex_dir = self.fake_home / ".codex" / "sessions" / "2026" / "11" / "30"
        codex_dir.mkdir(parents=True)
        (codex_dir / "rollout-codex-1.jsonl").write_text(
            json.dumps(
                {
                    "type": "session_meta",
                    "timestamp": "2026-11-30T12:00:00Z",
                    "payload": {"id": "cx_native_1", "cwd": str(self.repo_dir)},
                }
            )
            + "\n"
            + json.dumps(
                {
                    "type": "event_msg",
                    "timestamp": "2026-11-30T12:00:01Z",
                    "payload": {"type": "user_message", "message": "Add keyboard shortcuts"},
                }
            )
            + "\n"
            + json.dumps(
                {
                    "type": "response_item",
                    "timestamp": "2026-11-30T12:00:04Z",
                    "payload": {"role": "assistant", "content": [{"type": "output_text", "text": "Added Cmd+K shortcut."}]},
                }
            )
            + "\n",
            encoding="utf-8",
        )

        status, _, disc = self.request("GET", f"/api/worktrees/{self.wt_id}/native-sessions")
        self.assertEqual(status, 200)
        found_ids = {(s["agent_type"], s["provider_session_id"]) for s in disc["sessions"]}
        self.assertEqual(found_ids, {("claude", "cl_native_1"), ("codex", "cx_native_1")})

        status, _, imp_cl = self.request(
            "POST",
            f"/api/worktrees/{self.wt_id}/native-sessions/import",
            body={"agent_type": "claude", "provider_session_id": "cl_native_1"},
        )
        self.assertEqual(status, 201)
        cl_sid = imp_cl["session"]["id"]
        self.assertEqual(imp_cl["session"]["title"], "Refactor database layer")
        _, _, cl_msgs = self.request("GET", f"/api/sessions/{cl_sid}/messages")
        self.assertEqual(len(cl_msgs["messages"]), 2)
        self.assertEqual(cl_msgs["messages"][0]["metadata"].get("provider_uuid"), "cl_imp_user_1")
        self.assertEqual(cl_msgs["messages"][1]["content"], "Refactored store.py cleanly.")
        self.assertEqual(cl_msgs["messages"][1]["metadata"].get("provider_uuid"), "cl_imp_asst_1")

        status, _, imp_cx = self.request(
            "POST",
            f"/api/worktrees/{self.wt_id}/native-sessions/import",
            body={"agent_type": "codex", "provider_session_id": "cx_native_1", "title": "Shortcuts"},
        )
        self.assertEqual(status, 201)
        cx_sid = imp_cx["session"]["id"]
        self.assertEqual(imp_cx["session"]["title"], "Shortcuts")
        _, _, cx_msgs = self.request("GET", f"/api/sessions/{cx_sid}/messages")
        self.assertEqual(len(cx_msgs["messages"]), 2)
        self.assertEqual(cx_msgs["messages"][1]["content"], "Added Cmd+K shortcut.")

        status, _, _ = self.request(
            "POST",
            f"/api/worktrees/{self.wt_id}/native-sessions/import",
            body={"agent_type": "claude", "provider_session_id": "cl_other_dir"},
        )
        self.assertEqual(status, 404)

    def test_file_explorer_viewer_atomic_save_and_security_boundaries(self) -> None:
        (self.repo_dir / "src").mkdir()
        (self.repo_dir / "src" / "helper.ts").write_text("export const x: number = 42;\n", encoding="utf-8")
        (self.repo_dir / "logo.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x01")
        outside_file = self.tmp_dir / "outside_secret.txt"
        outside_file.write_text("DO_NOT_READ", encoding="utf-8")
        escape_link = self.repo_dir / "escape_link.txt"
        escape_link.symlink_to(outside_file)

        status, _, root_listing = self.request("GET", f"/api/worktrees/{self.wt_id}/files")
        self.assertEqual(status, 200)
        names = [e["name"] for e in root_listing["entries"]]
        self.assertEqual(names[0], "src")
        self.assertEqual(root_listing["entries"][0]["type"], "dir")
        self.assertNotIn(".git", names)
        self.assertNotIn("escape_link.txt", names)

        status, _, search_res = self.request("GET", f"/api/worktrees/{self.wt_id}/files?q=helper")
        self.assertEqual(status, 200)
        self.assertEqual([e["path"] for e in search_res["entries"]], ["src/helper.ts"])

        status, _, ts_file = self.request("GET", f"/api/worktrees/{self.wt_id}/file?path=src/helper.ts")
        self.assertEqual(status, 200)
        self.assertEqual(ts_file["language"], "typescript")
        self.assertFalse(ts_file["is_binary"])
        self.assertFalse(ts_file["truncated"])
        self.assertEqual(ts_file["line_count"], 1)
        self.assertIn("export const x", ts_file["content"])

        status, _, bin_file = self.request("GET", f"/api/worktrees/{self.wt_id}/file?path=logo.bin")
        self.assertEqual(status, 200)
        self.assertTrue(bin_file["is_binary"])
        self.assertEqual(bin_file["content"], "")

        status, _, saved = self.request(
            "PUT",
            f"/api/worktrees/{self.wt_id}/file",
            body={"path": "src/helper.ts", "content": "export const x: number = 99;\nexport const y = 1;\n"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["line_count"], 2)
        self.assertEqual(
            (self.repo_dir / "src" / "helper.ts").read_text(encoding="utf-8"),
            "export const x: number = 99;\nexport const y = 1;\n",
        )

        for bad_path in ("../outside_secret.txt", "/etc/passwd", ".git/config", "escape_link.txt"):
            status, _, _ = self.request("GET", f"/api/worktrees/{self.wt_id}/file?path={bad_path}")
            self.assertIn(status, (400, 403), f"Expected 400/403 reading {bad_path}, got {status}")
            status, _, _ = self.request(
                "PUT",
                f"/api/worktrees/{self.wt_id}/file",
                body={"path": bad_path, "content": "pwned"},
            )
            self.assertIn(status, (400, 403), f"Expected 400/403 writing {bad_path}, got {status}")
        self.assertEqual(outside_file.read_text(encoding="utf-8"), "DO_NOT_READ")

    def test_idempotent_v1_to_v2_sqlite_migration_and_title_derivation(self) -> None:
        self.assertEqual(derive_session_title("@src/app.py   Fix\n  auth   bug"), "Fix auth bug")
        long_title = derive_session_title("Implement comprehensive multi-worktree structured chat streaming protocol for enterprise")
        self.assertLessEqual(len(long_title), 56)
        self.assertTrue(long_title.endswith("…"))

        legacy_db = self.tmp_dir / "legacy_v1.db"
        conn = sqlite3.connect(str(legacy_db))
        conn.executescript(
            """
            CREATE TABLE repos (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                path TEXT NOT NULL UNIQUE,
                default_branch TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE worktrees (
                id TEXT PRIMARY KEY,
                repo_id TEXT NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                path TEXT NOT NULL UNIQUE,
                branch TEXT NOT NULL,
                is_main INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                worktree_id TEXT NOT NULL REFERENCES worktrees(id) ON DELETE CASCADE,
                title TEXT NOT NULL,
                agent_type TEXT NOT NULL,
                command TEXT NOT NULL,
                cwd TEXT NOT NULL,
                tmux_session TEXT,
                env_overrides_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );
            CREATE TABLE diff_notes (
                id TEXT PRIMARY KEY,
                worktree_id TEXT NOT NULL REFERENCES worktrees(id) ON DELETE CASCADE,
                file_path TEXT NOT NULL,
                line_number INTEGER NOT NULL,
                side TEXT NOT NULL,
                body TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                created_at TEXT NOT NULL
            );
            INSERT INTO repos VALUES ('r1', 'demo', '/tmp/demo', 'main', '2026-01-01T00:00:00Z');
            INSERT INTO worktrees VALUES ('w1', 'r1', 'main', '/tmp/demo', 'main', 1, '2026-01-01T00:00:00Z');
            INSERT INTO sessions VALUES ('s1', 'w1', 'Old Shell', 'shell', '/bin/sh', '/tmp/demo', NULL, '{}', '2026-01-01T00:00:00Z');
            INSERT INTO diff_notes VALUES ('n1', 'w1', 'app.py', 1, 'new', 'legacy note', 'open', '2026-01-01T00:00:00Z');
            """
        )
        conn.commit()
        conn.close()

        store1 = Store(str(legacy_db))
        try:
            tables = {
                row["name"]
                for row in store1._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            self.assertNotIn("diff_notes", tables)
            self.assertIn("app_settings", tables)
            self.assertEqual(store1.get_setting("orca_ctl_enabled", "1"), "1")
            store1.set_setting("orca_ctl_enabled", "0")
            self.assertEqual(store1.get_setting("orca_ctl_enabled", "1"), "0")
            migrated = store1.get_session("s1")
            self.assertIsNotNone(migrated)
            assert migrated is not None
            self.assertEqual(migrated.mode, "terminal")
            self.assertEqual(migrated.permission_mode, "full")
            self.assertEqual(migrated.title_source, "default")
            self.assertEqual(migrated.updated_at, "2026-01-01T00:00:00Z")
            self.assertEqual(migrated.parent_session_id, "")

            msg = store1.append_chat_message("s1", "user", "text", "hello migrated")
            self.assertEqual(msg.seq, 1)
            self.assertEqual(len(store1.list_chat_messages("s1")), 1)
        finally:
            store1.close()

        store2 = Store(str(legacy_db))
        try:
            self.assertEqual(len(store2.list_chat_messages("s1")), 1)
            updated = store2.update_session("s1", title="Renamed Legacy", title_source="user")
            self.assertIsNotNone(updated)
            assert updated is not None
            self.assertEqual(updated.title, "Renamed Legacy")
        finally:
            store2.close()


class TestV2AuditRegressionFixes(V2BackendTestBase):
    def test_keepalive_framing_on_steer_rewind_interrupt_and_415_content_type(self) -> None:
        log_file = self.tmp_dir / "claude_ka_log.jsonl"
        _create_mock_claude(self.fake_bin, log_file)

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude"},
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
        try:
            ws_chat.recv_json(timeout=3.0)
            status, _, sent = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "STEER_WAIT keepalive"},
            )
            self.assertEqual(status, 202)
            first_msg_id = sent["message"]["id"]
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "message_delta" and "Working on:" in msg.get("delta", ""),
                timeout=5.0,
            )

            conn.request(
                "POST",
                f"/api/sessions/{sid}/steer",
                body=json.dumps({"text": "Pivot cleanly"}).encode("utf-8"),
                headers={
                    "X-Orca-Token": self.auth_token,
                    "Content-Type": "application/json",
                },
            )
            r_steer = conn.getresponse()
            body_steer = json.loads(r_steer.read().decode("utf-8"))
            self.assertEqual(r_steer.status, 202)
            self.assertTrue(body_steer["message"]["metadata"]["steered"])
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=5.0,
            )

            conn.request(
                "POST",
                f"/api/sessions/{sid}/interrupt",
                body=b"{}",
                headers={
                    "X-Orca-Token": self.auth_token,
                    "Content-Type": "application/json",
                },
            )
            r1 = conn.getresponse()
            body1 = json.loads(r1.read().decode("utf-8"))
            self.assertEqual(r1.status, 200)
            self.assertTrue(body1["ok"])

            conn.request(
                "POST",
                f"/api/sessions/{sid}/rewind",
                body=json.dumps({"message_id": first_msg_id}).encode("utf-8"),
                headers={
                    "X-Orca-Token": self.auth_token,
                    "Content-Type": "application/json",
                },
            )
            r2 = conn.getresponse()
            body2 = json.loads(r2.read().decode("utf-8"))
            self.assertEqual(r2.status, 200)
            self.assertTrue(body2["ok"])
            self.assertEqual(body2["rewound_text"], "STEER_WAIT keepalive")

            conn.request(
                "GET",
                "/api/repos",
                headers={"X-Orca-Token": self.auth_token},
            )
            r3 = conn.getresponse()
            body3 = json.loads(r3.read().decode("utf-8"))
            self.assertEqual(r3.status, 200)
            self.assertEqual(len(body3["repos"]), 1)

            for endpoint in ("interrupt", "steer", "rewind"):
                c415 = http.client.HTTPConnection(self.host, self.port, timeout=10)
                try:
                    c415.request(
                        "POST",
                        f"/api/sessions/{sid}/{endpoint}",
                        body=b"{}",
                        headers={
                            "X-Orca-Token": self.auth_token,
                            "Content-Type": "text/plain",
                        },
                    )
                    r415 = c415.getresponse()
                    r415.read()
                    self.assertEqual(r415.status, 415)
                    self.assertEqual((r415.getheader("Connection") or "").lower(), "close")
                finally:
                    c415.close()
        finally:
            conn.close()
            ws_chat.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_codex_app_server_ignores_user_message_passes_resume_policy_and_safe_interrupt(self) -> None:
        log_file = self.tmp_dir / "codex_audit_log.jsonl"
        script = f"""#!/usr/bin/python3
import json, sys

LOG = {str(log_file)!r}
args = sys.argv[1:]

def record(entry):
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

if args == ["--version"]:
    print("codex-cli 0.172.0", flush=True)
    sys.exit(0)
if args == ["app-server", "--help"]:
    print("Usage: codex app-server", flush=True)
    sys.exit(0)
if args != ["app-server"]:
    sys.exit(1)

thread_id = "thr_resumed_42"
turn_counter = 0

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    record(msg)
    method = msg.get("method")
    rpc_id = msg.get("id")
    params = msg.get("params") or {{}}
    if method == "initialize":
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"serverInfo": {{"name": "codex"}}}}}})
    elif method == "initialized":
        continue
    elif method == "thread/resume":
        thread_id = params.get("threadId") or thread_id
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"thread": {{"id": thread_id, "model": "gpt-5.4"}}}}}})
    elif method == "turn/interrupt":
        emit({{"jsonrpc": "2.0", "id": rpc_id, "error": {{"code": -32000, "message": "Turn already completed"}}}})
    elif method == "turn/start":
        turn_counter += 1
        turn_id = f"turn_{{turn_counter}}"
        inp = params.get("input") or []
        user_text = inp[0].get("text", "") if inp else ""
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"turn": {{"id": turn_id}}}}}})
        emit({{"jsonrpc": "2.0", "method": "turn/started", "params": {{"turn": {{"id": turn_id}}}}}})
        emit({{"jsonrpc": "2.0", "method": "item/started", "params": {{"item": {{"id": "u1", "type": "userMessage", "text": user_text}}}}}})
        emit({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"item": {{"id": "u1", "type": "userMessage", "text": user_text}}}}}})
        emit({{"jsonrpc": "2.0", "method": "item/started", "params": {{"item": {{"id": "a1", "type": "agentMessage"}}}}}})
        emit({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"item": {{"id": "a1", "type": "agentMessage", "text": "Reply: " + user_text}}}}}})
        emit({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"turn": {{"id": turn_id, "status": "completed"}}}}}})
"""
        _write_executable(self.fake_bin / "codex", script)

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={
                "worktree_id": self.wt_id,
                "agent_type": "codex",
                "permission_mode": PermissionMode.READ_ONLY.value,
                "provider_session_id": "thr_resumed_42",
            },
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws_chat.recv_json(timeout=3.0)
            status, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "Audit permissions"},
            )
            self.assertEqual(status, 202)
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )

            _, _, state = self.request("GET", f"/api/sessions/{sid}/messages")
            assistant_texts = [
                m["content"]
                for m in state["messages"]
                if m["role"] == "assistant" and m["kind"] == "text"
            ]
            self.assertEqual(assistant_texts, ["Reply: Audit permissions"])

            live_session = self.app.chat_manager.get(sid)
            self.assertIsNotNone(live_session)
            assert live_session is not None
            adapter = live_session._adapter
            self.assertIsInstance(adapter, CodexAppServerAdapter)
            assert isinstance(adapter, CodexAppServerAdapter)
            self.assertIsNone(adapter._turn_id)
            orig_pid = adapter._proc.pid if adapter._proc is not None else None
            self.assertIsNotNone(orig_pid)

            status, _, intr = self.request("POST", f"/api/sessions/{sid}/interrupt", body={})
            self.assertEqual(status, 200)
            self.assertTrue(intr["ok"])
            self.assertTrue(adapter.is_alive())
            self.assertEqual(adapter._proc.pid if adapter._proc is not None else None, orig_pid)

            adapter._turn_id = "stale_turn_99"
            adapter.interrupt()
            self.assertTrue(adapter.is_alive())
            self.assertEqual(adapter._proc.pid if adapter._proc is not None else None, orig_pid)
            adapter._turn_id = None

            status, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "Second turn on same server"},
            )
            self.assertEqual(status, 202)
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )
            self.assertEqual(adapter._proc.pid if adapter._proc is not None else None, orig_pid)

            rpcs = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            resume_rpc = next(r for r in rpcs if r.get("method") == "thread/resume")
            self.assertEqual(resume_rpc["params"]["approvalPolicy"], "on-request")
            self.assertEqual(resume_rpc["params"]["sandbox"], "read-only")
            turn_rpc = next(r for r in rpcs if r.get("method") == "turn/start")
            self.assertEqual(turn_rpc["params"]["approvalPolicy"], "on-request")
            self.assertEqual(turn_rpc["params"]["sandbox"], "read-only")
        finally:
            ws_chat.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_codex_exec_drains_large_stderr_without_deadlock_and_enforces_flags_and_concurrency(self) -> None:
        log_file = self.tmp_dir / "codex_exec_stderr_log.jsonl"
        script = f"""#!/usr/bin/python3
import json, sys, time

LOG = {str(log_file)!r}
args = sys.argv[1:]
with open(LOG, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": args}}) + "\\n")

if args == ["--version"]:
    print("codex-cli 0.140.0", flush=True)
    sys.exit(0)
if args and args[0] == "app-server":
    sys.stderr.write("error: unrecognized subcommand 'app-server'\\n")
    sys.exit(2)
if args and args[0] == "exec":
    prompt = sys.stdin.read().strip()
    if "SLOW_TURN" in prompt:
        time.sleep(0.35)
    else:
        chunk = ("stderr-progress-line-" + ("x" * 100) + "\\n") * 1200
        sys.stderr.write(chunk)
        sys.stderr.flush()
    for ev in (
        {{"type": "thread.started", "thread_id": "thr_exec_128k"}},
        {{"type": "item.completed", "item": {{"id": "m1", "type": "agent_message", "text": "Drained: " + prompt}}}},
        {{"type": "turn.completed", "usage": {{"input_tokens": 5, "output_tokens": 5}}}},
    ):
        sys.stdout.write(json.dumps(ev) + "\\n")
        sys.stdout.flush()
    sys.exit(0)
sys.exit(1)
"""
        _write_executable(self.fake_bin / "codex", script)

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={
                "worktree_id": self.wt_id,
                "agent_type": "codex",
                "permission_mode": PermissionMode.READ_ONLY.value,
            },
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws_chat.recv_json(timeout=3.0)
            status, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "Emit huge stderr"},
            )
            self.assertEqual(status, 202)
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )
            _, _, state = self.request("GET", f"/api/sessions/{sid}/messages")
            texts = [m["content"] for m in state["messages"] if m["role"] == "assistant" and m["kind"] == "text"]
            self.assertIn("Drained: Emit huge stderr", texts)

            status, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "SLOW_TURN"},
            )
            self.assertEqual(status, 202)
            status_conflict, _, conflict_body = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "Concurrent turn"},
            )
            self.assertEqual(status_conflict, 409)
            self.assertIn("already in progress", conflict_body["error"].lower())

            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )

            calls = [json.loads(line)["argv"] for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            new_call = next(argv for argv in calls if argv[:2] == ["exec", "--json"])
            resume_call = next(argv for argv in calls if argv[:3] == ["exec", "resume", "--json"])
            self.assertIn("--sandbox", new_call)
            self.assertIn("read-only", new_call)
            self.assertIn("--sandbox", resume_call)
            self.assertIn("read-only", resume_call)

            live = self.app.chat_manager.get(sid)
            assert live is not None
            live.update_record_fields(permission_mode=PermissionMode.FULL.value)
            exec_adapter = CodexExecAdapter(live)
            full_resume_argv = exec_adapter._build_argv()
            self.assertIn("--dangerously-bypass-approvals-and-sandbox", full_resume_argv)
        finally:
            ws_chat.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_tool_file_path_relativization_and_stale_adapter_exit_guard(self) -> None:
        (self.repo_dir / "src").mkdir(exist_ok=True)
        validator_file = self.repo_dir / "src" / "validators.py"
        validator_file.write_text("def ok():\n    return True\n", encoding="utf-8")

        session = self.app.chat_manager.create_session(
            worktree_id=self.wt_id,
            cwd=str(self.repo_dir),
            agent_type="claude",
            check_binary=False,
        )
        self.app.store.create_session(session.record)
        try:
            claude_adapter = ClaudeStreamAdapter(session)
            abs_real = os.path.realpath(str(validator_file))
            claude_adapter._handle_assistant(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu_rel_1",
                                "name": "Edit",
                                "input": {"file_path": abs_real},
                            },
                            {
                                "type": "tool_use",
                                "id": "tu_out_1",
                                "name": "Read",
                                "input": {"file_path": "/etc/hosts"},
                            },
                        ],
                    },
                }
            )
            _, fc_summary, fc_meta = _summarize_codex_item_data(
                {
                    "type": "fileChange",
                    "changes": [{"path": abs_real, "kind": "update"}],
                },
                cwd=session.record.cwd,
            )
            self.assertEqual(fc_meta.get("file_path"), "src/validators.py")
            self.assertIn("src/validators.py", fc_summary)

            msgs = self.app.store.list_chat_messages(session.record.id)
            rel_msg = next(m for m in msgs if m.metadata.get("tool_use_id") == "tu_rel_1")
            self.assertEqual(rel_msg.metadata.get("file_path"), "src/validators.py")
            self.assertEqual(rel_msg.content, "Edit src/validators.py")
            out_msg = next(m for m in msgs if m.metadata.get("tool_use_id") == "tu_out_1")
            self.assertNotIn("file_path", out_msg.metadata)

            class _DummyAdapter(_BaseChatAdapter):
                def __init__(self) -> None:
                    self.stopped = False

                def is_alive(self) -> bool:
                    return not self.stopped

                def start(self) -> None:
                    pass

                def send_user_message(self, text: str) -> None:
                    pass

                def stop(self) -> Optional[int]:
                    self.stopped = True
                    return 0

            old_adapter = _DummyAdapter()
            new_adapter = _DummyAdapter()
            session._adapter = new_adapter
            session.set_status(SessionStatus.RUNNING)
            before_count = len(self.app.store.list_chat_messages(session.record.id))

            session.on_adapter_exit(old_adapter, 1, "stale crash")
            self.assertIs(session._adapter, new_adapter)
            self.assertEqual(session.status, SessionStatus.RUNNING)
            self.assertEqual(len(self.app.store.list_chat_messages(session.record.id)), before_count)

            session.terminate()
            self.assertTrue(new_adapter.stopped)
            self.assertEqual(session.status, SessionStatus.EXITED)
            with self.assertRaises(ConflictError):
                with session._adapter_lifecycle_lock:
                    session._ensure_adapter_unlocked()
        finally:
            self.app.chat_manager.terminate_session(session.record.id)
            self.app.store.delete_session(session.record.id)

    def test_available_models_discovery_and_session_model_switch(self) -> None:
        claude_dir = Path(self.fake_home) / ".claude"
        codex_dir = Path(self.fake_home) / ".codex"
        claude_dir.mkdir(parents=True, exist_ok=True)
        codex_dir.mkdir(parents=True, exist_ok=True)
        (claude_dir / "settings.json").write_text(
            json.dumps({"model": "corp-claude-internal", "env": {"ANTHROPIC_MODEL": "corp-env-sonnet"}}),
            encoding="utf-8",
        )
        (codex_dir / "config.toml").write_text(
            'model = "corp-codex-v1"\n[profiles.fast]\nmodel = "corp-codex-fast"\n',
            encoding="utf-8",
        )

        status, _, health = self.request("GET", "/api/health")
        self.assertEqual(status, 200)
        models = health["available_models"]
        claude_ids = [m["id"] for m in models["claude"]]
        codex_ids = [m["id"] for m in models["codex"]]
        self.assertIn("corp-claude-internal", claude_ids)
        self.assertIn("corp-env-sonnet", claude_ids)
        self.assertIn("corp-codex-v1", codex_ids)
        self.assertIn("corp-codex-fast", codex_ids)
        self.assertNotIn("o4-mini", codex_ids)

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude"},
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]
        try:
            status, _, patched = self.request(
                "PATCH",
                f"/api/sessions/{sid}",
                body={"model": "corp-custom-gateway-model", "reasoning_effort": "xhigh"},
            )
            self.assertEqual(status, 200)
            self.assertEqual(patched["session"]["model"], "corp-custom-gateway-model")
            self.assertEqual(patched["session"]["reasoning_effort"], "xhigh")

            status, _, cleared = self.request(
                "PATCH",
                f"/api/sessions/{sid}",
                body={"model": "", "reasoning_effort": ""},
            )
            self.assertEqual(status, 200)
            self.assertEqual(cleared["session"]["model"], "")
            self.assertEqual(cleared["session"]["reasoning_effort"], "")
        finally:
            self.request("DELETE", f"/api/sessions/{sid}")


class TestV3SteerRewindAndSubtraction(V2BackendTestBase):
    def test_claude_mid_turn_steer_and_rewind_mid_and_first_turn(self) -> None:
        log_file = self.tmp_dir / "claude_v3_log.jsonl"
        _create_mock_claude(self.fake_bin, log_file)

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude"},
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        ws_events = RawWSClient(self.host, self.port, f"/ws/events?token={self.auth_token}")
        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws_chat.recv_json(timeout=3.0)

            st_idle_steer, _, err_idle = self.request(
                "POST",
                f"/api/sessions/{sid}/steer",
                body={"text": "Cannot steer while idle"},
            )
            self.assertEqual(st_idle_steer, 409)
            self.assertIn("not running", err_idle["error"].lower())

            status, _, sent1 = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "First prompt"},
            )
            self.assertEqual(status, 202)
            msg1_id = sent1["message"]["id"]
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )

            _, _, after_turn1 = self.request("GET", f"/api/sessions/{sid}/messages")
            asst1 = next(m for m in after_turn1["messages"] if m["role"] == "assistant" and m["kind"] == "text")
            self.assertEqual(asst1["metadata"].get("provider_uuid"), "asst_uuid_1")

            status, _, sent2 = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "STEER_WAIT second turn"},
            )
            self.assertEqual(status, 202)
            msg2_id = sent2["message"]["id"]
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "message_delta" and "Working on:" in msg.get("delta", ""),
                timeout=5.0,
            )

            st_rw_running, _, err_rw = self.request(
                "POST",
                f"/api/sessions/{sid}/rewind",
                body={"message_id": msg2_id},
            )
            self.assertEqual(st_rw_running, 409)
            self.assertIn("stop", err_rw["error"].lower())

            status, _, steered = self.request(
                "POST",
                f"/api/sessions/{sid}/steer",
                body={"text": "Use stricter typing"},
            )
            self.assertEqual(status, 202)
            self.assertTrue(steered["message"]["metadata"].get("steered"))
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )

            _, _, after_steer = self.request("GET", f"/api/sessions/{sid}/messages")
            asst_texts = [m["content"] for m in after_steer["messages"] if m["role"] == "assistant" and m["kind"] == "text"]
            self.assertIn("Steered: Use stricter typing", asst_texts)

            status, _, rw_mid = self.request(
                "POST",
                f"/api/sessions/{sid}/rewind",
                body={"message_id": msg2_id},
            )
            self.assertEqual(status, 200)
            self.assertTrue(rw_mid["ok"])
            self.assertEqual(rw_mid["rewound_text"], "STEER_WAIT second turn")
            self.assertEqual(rw_mid["session"]["provider_session_id"], "claude_sess_98765")
            remaining_user_texts = [m["content"] for m in rw_mid["messages"] if m["role"] == "user"]
            self.assertEqual(remaining_user_texts, ["First prompt"])

            snap_evs = self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "snapshot",
                timeout=4.0,
            )
            snap_after_rw = next(e for e in snap_evs if e.get("type") == "snapshot")
            self.assertEqual([m["content"] for m in snap_after_rw["messages"] if m["role"] == "user"], ["First prompt"])

            self.drain_until(
                ws_events,
                lambda msg, _: msg.get("type") == "session_updated" and msg["session"]["id"] == sid,
                timeout=4.0,
            )

            status, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "Replacement second prompt"},
            )
            self.assertEqual(status, 202)
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )

            log_entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            spawns = [e for e in log_entries if e["kind"] == "spawn" and "--include-partial-messages" in e["argv"]]
            self.assertGreaterEqual(len(spawns), 2)
            resumed_argv = spawns[-1]["argv"]
            self.assertIn("--resume", resumed_argv)
            self.assertIn("claude_sess_98765", resumed_argv)
            self.assertIn("--resume-session-at", resumed_argv)
            self.assertIn("asst_uuid_1", resumed_argv)
            steer_logs = [e for e in log_entries if e["kind"] == "steer_stdin"]
            self.assertTrue(any(e["msg"]["message"]["content"] == "Use stricter typing" for e in steer_logs))

            status, _, rw_first = self.request(
                "POST",
                f"/api/sessions/{sid}/rewind",
                body={"message_id": msg1_id},
            )
            self.assertEqual(status, 200)
            self.assertEqual(rw_first["rewound_text"], "First prompt")
            self.assertEqual(rw_first["messages"], [])
            self.assertEqual(rw_first["session"]["provider_session_id"], "")
        finally:
            ws_chat.close()
            ws_events.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_codex_app_server_steer_and_rewind_via_http_and_ws(self) -> None:
        log_file = self.tmp_dir / "codex_v3_log.jsonl"
        _create_mock_codex_app_server(self.fake_bin, log_file)

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "codex"},
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        ws_events = RawWSClient(self.host, self.port, f"/ws/events?token={self.auth_token}")
        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws_chat.recv_json(timeout=3.0)

            st_idle, _, _ = self.request("POST", f"/api/sessions/{sid}/steer", body={"text": "Idle steer"})
            self.assertEqual(st_idle, 409)

            status, _, sent1 = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "SIMPLE_REPLY turn one"},
            )
            self.assertEqual(status, 202)
            msg1_id = sent1["message"]["id"]
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )

            _, _, state1 = self.request("GET", f"/api/sessions/{sid}/messages")
            user1 = next(m for m in state1["messages"] if m["id"] == msg1_id)
            self.assertEqual(user1["metadata"].get("turn_id"), "turn_1")

            status, _, sent2 = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "STEER_WAIT turn two"},
            )
            self.assertEqual(status, 202)
            msg2_id = sent2["message"]["id"]
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "message_delta" and "Running long task" in msg.get("delta", ""),
                timeout=5.0,
            )

            st_rw_running, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/rewind",
                body={"message_id": msg2_id},
            )
            self.assertEqual(st_rw_running, 409)

            ws_chat.send_json({"type": "steer", "text": "Focus on edge cases"})
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )

            _, _, state2 = self.request("GET", f"/api/sessions/{sid}/messages")
            user2 = next(m for m in state2["messages"] if m["id"] == msg2_id)
            self.assertEqual(user2["metadata"].get("turn_id"), "turn_2")
            self.assertTrue(any(m["role"] == "user" and m["metadata"].get("steered") for m in state2["messages"]))
            self.assertTrue(
                any("Steered: Focus on edge cases" in m["content"] for m in state2["messages"] if m["role"] == "assistant")
            )

            ws_chat.send_json({"type": "rewind", "message_id": msg2_id})
            snap_evs = self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "snapshot",
                timeout=5.0,
            )
            snap = next(e for e in snap_evs if e.get("type") == "snapshot")
            self.assertEqual([m["id"] for m in snap["messages"] if m["role"] == "user"], [msg1_id])
            self.drain_until(
                ws_events,
                lambda msg, _: msg.get("type") == "session_updated" and msg["session"]["id"] == sid,
                timeout=4.0,
            )

            log_entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            steer_rpc = next(e["msg"] for e in log_entries if e["kind"] == "rpc" and e["msg"].get("method") == "turn/steer")
            self.assertEqual(steer_rpc["params"]["threadId"], "thr_codex_01")
            self.assertEqual(steer_rpc["params"]["expectedTurnId"], "turn_2")
            self.assertEqual(steer_rpc["params"]["input"], [{"type": "text", "text": "Focus on edge cases"}])

            revert_rpc = next(e["msg"] for e in log_entries if e["kind"] == "rpc" and e["msg"].get("method") == "thread/revert")
            self.assertEqual(revert_rpc["params"]["threadId"], "thr_codex_01")
            self.assertEqual(revert_rpc["params"]["beforeTurnId"], "turn_2")
        finally:
            ws_chat.close()
            ws_events.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_terminal_mode_rejection_for_chat_agents_and_opencode_removed(self) -> None:
        _create_mock_claude(self.fake_bin, self.tmp_dir / "cl_rej.jsonl")
        _create_mock_codex_exec_only(self.fake_bin, self.tmp_dir / "cx_rej.jsonl")

        status, _, health = self.request("GET", "/api/health")
        self.assertEqual(status, 200)
        agent_ids = [a["id"] for a in health["detected_agents"]]
        self.assertEqual(agent_ids, ["claude", "codex", "shell"])
        self.assertNotIn("opencode", agent_ids)

        for chat_agent in ("claude", "codex"):
            st_term, _, err_term = self.request(
                "POST",
                "/api/sessions",
                body={"worktree_id": self.wt_id, "agent_type": chat_agent, "mode": "terminal"},
            )
            self.assertEqual(st_term, 400)
            self.assertIn("chat mode", err_term["error"].lower())

        st_oc, _, _ = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "opencode"},
        )
        self.assertEqual(st_oc, 400)

        st_shell_chat, _, _ = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "shell", "mode": "chat"},
        )
        self.assertEqual(st_shell_chat, 400)

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "codex"},
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]
        try:
            live = self.app.chat_manager.get(sid)
            assert live is not None
            live._use_codex_exec_fallback = True
            live._adapter = CodexExecAdapter(live)
            live._adapter.start()
            live.set_status(SessionStatus.RUNNING)
            st_exec_steer, _, err_exec = self.request(
                "POST",
                f"/api/sessions/{sid}/steer",
                body={"text": "Steer exec"},
            )
            self.assertEqual(st_exec_steer, 400)
            self.assertIn("app-server", err_exec["error"].lower())
        finally:
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_probe_claude_and_codex_models_unbuffered_burst_read(self) -> None:
        claude_burst = self.fake_bin / "claude_burst"
        _write_executable(
            claude_burst,
            """#!/usr/bin/python3
import json, os, sys

raw = sys.stdin.readline()
req = json.loads(raw)
req_id = req.get("request_id", "")
burst = (
    json.dumps({"type": "system", "subtype": "init", "session_id": "probe_s1", "model": "claude-sonnet-4-6"})
    + "\\n"
    + json.dumps({
        "type": "control_response",
        "response": {
            "subtype": "success",
            "request_id": req_id,
            "response": {
                "models": [
                    {"value": "default", "displayName": "Default"},
                    {
                        "value": "claude-opus-4-6",
                        "displayName": "Claude Opus 4.6",
                        "resolvedModel": "claude-opus-4-6-20260501",
                        "supportedEffortLevels": ["low", "medium", "high"],
                    },
                    {
                        "value": "claude-sonnet-4-6",
                        "displayName": "Claude Sonnet 4.6",
                        "supportedEffortLevels": ["medium", "high"],
                    },
                ]
            },
        },
    })
    + "\\n"
).encode("utf-8")
os.write(1, burst)
sys.stdin.read()
""",
        )
        claude_models = _probe_claude_models(str(claude_burst))
        self.assertEqual([m["id"] for m in claude_models], ["claude-opus-4-6", "claude-sonnet-4-6"])
        self.assertEqual(claude_models[0]["supported_efforts"], ["low", "medium", "high"])

        codex_burst = self.fake_bin / "codex_burst"
        _write_executable(
            codex_burst,
            """#!/usr/bin/python3
import json, os, sys

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method = msg.get("method")
    rpc_id = msg.get("id")
    if method == "initialize":
        burst = (
            json.dumps({"jsonrpc": "2.0", "id": rpc_id, "result": {"serverInfo": {"name": "codex"}}})
            + "\\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notice", "params": {"ok": True}})
            + "\\n"
        ).encode("utf-8")
        os.write(1, burst)
    elif method == "model/list":
        payload = (
            json.dumps({
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "data": [
                        {
                            "id": "gpt-5.4",
                            "displayName": "GPT-5.4",
                            "supportedReasoningEfforts": [{"reasoningEffort": "medium"}, {"reasoningEffort": "high"}],
                            "defaultReasoningEffort": "medium",
                            "isDefault": True,
                        }
                    ]
                },
            })
            + "\\n"
        ).encode("utf-8")
        os.write(1, payload)
""",
        )
        codex_models = _probe_codex_models(str(codex_burst))
        self.assertEqual([m["id"] for m in codex_models], ["gpt-5.4"])
        self.assertEqual(codex_models[0]["supported_efforts"], ["medium", "high"])
        self.assertTrue(codex_models[0]["is_default"])

    def test_failed_steer_leaves_no_phantom_message_and_codex_mid_rewind_fidelity(self) -> None:
        log_file = self.tmp_dir / "codex_fail_log.jsonl"
        script = f"""#!/usr/bin/python3
import json, sys

LOG = {str(log_file)!r}
args = sys.argv[1:]

def record(entry):
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

if args == ["--version"]:
    print("codex-cli 0.172.0", flush=True)
    sys.exit(0)
if args == ["app-server", "--help"]:
    print("Usage: codex app-server", flush=True)
    sys.exit(0)
if args != ["app-server"]:
    sys.exit(1)

thread_id = "thr_fail_test_1"
turn_counter = 0
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    record(msg)
    method = msg.get("method")
    rpc_id = msg.get("id")
    params = msg.get("params") or {{}}
    if method == "initialize":
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"serverInfo": {{"name": "codex"}}}}}})
    elif method == "initialized":
        continue
    elif method == "thread/start":
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"thread": {{"id": thread_id, "model": "gpt-5.4"}}}}}})
    elif method == "thread/resume":
        if params.get("threadId") == "thr_resume_fail":
            emit({{"jsonrpc": "2.0", "id": rpc_id, "error": {{"code": -32001, "message": "Thread not found"}}}})
        else:
            thread_id = params.get("threadId") or thread_id
            emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"thread": {{"id": thread_id, "model": "gpt-5.4"}}}}}})
    elif method == "turn/start":
        turn_counter += 1
        turn_id = f"turn_{{turn_counter}}"
        inp = params.get("input") or []
        user_text = inp[0].get("text", "") if inp else ""
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"turn": {{"id": turn_id}}}}}})
        emit({{"jsonrpc": "2.0", "method": "turn/started", "params": {{"turn": {{"id": turn_id}}}}}})
        if "STEER_FAIL" in user_text:
            emit({{"jsonrpc": "2.0", "method": "item/started", "params": {{"item": {{"id": "it_sf", "type": "agentMessage"}}}}}})
            emit({{"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {{"itemId": "it_sf", "delta": "Busy working..."}}}})
            for next_raw in sys.stdin:
                next_raw = next_raw.strip()
                if not next_raw:
                    continue
                next_msg = json.loads(next_raw)
                record(next_msg)
                if next_msg.get("method") == "turn/steer":
                    emit({{"jsonrpc": "2.0", "id": next_msg.get("id"), "error": {{"code": -32000, "message": "Turn already finishing"}}}})
                elif next_msg.get("method") == "turn/interrupt":
                    emit({{"jsonrpc": "2.0", "id": next_msg.get("id"), "result": {{"ok": True}}}})
                    emit({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"item": {{"id": "it_sf", "type": "agentMessage", "text": "Busy working..."}}}}}})
                    emit({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"turn": {{"id": turn_id, "status": "interrupted"}}}}}})
                    break
        else:
            emit({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"item": {{"id": f"it_{{turn_counter}}", "type": "agentMessage", "text": "Done"}}}}}})
            emit({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"turn": {{"id": turn_id, "status": "completed"}}}}}})
"""
        _write_executable(self.fake_bin / "codex", script)

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "codex"},
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws_chat.recv_json(timeout=3.0)
            st_send, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "STEER_FAIL run"},
            )
            self.assertEqual(st_send, 202)
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "message_delta" and "Busy working" in msg.get("delta", ""),
                timeout=5.0,
            )

            st_steer, _, steer_err = self.request(
                "POST",
                f"/api/sessions/{sid}/steer",
                body={"text": "Phantom steer text"},
            )
            self.assertEqual(st_steer, 400)
            self.assertIn("Turn already finishing", steer_err["error"])

            db_msgs = self.app.store.list_chat_messages(sid)
            self.assertFalse(any(m.content == "Phantom steer text" for m in db_msgs))
            self.assertFalse(any(m.metadata.get("steered") for m in db_msgs))

            st_intr, _, _ = self.request("POST", f"/api/sessions/{sid}/interrupt", body={})
            self.assertEqual(st_intr, 200)
            idle_evs = self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=5.0,
            )
            self.assertFalse(
                any(
                    e.get("type") == "message_added" and e["message"].get("content") == "Phantom steer text"
                    for e in idle_evs
                )
            )

            anchorless_user = self.app.store.append_chat_message(
                session_id=sid,
                role="user",
                kind="text",
                content="Imported or steered prompt without turn_id",
                metadata={},
                status="done",
            )
            self.app.store.append_chat_message(
                session_id=sid,
                role="assistant",
                kind="text",
                content="Reply to anchorless prompt",
                metadata={},
                status="done",
            )
            before_ids = [m.id for m in self.app.store.list_chat_messages(sid)]

            st_rw_no_anchor, _, rw_err = self.request(
                "POST",
                f"/api/sessions/{sid}/rewind",
                body={"message_id": anchorless_user.id},
            )
            self.assertEqual(st_rw_no_anchor, 400)
            self.assertIn("turn anchor", rw_err["error"].lower())
            self.assertEqual([m.id for m in self.app.store.list_chat_messages(sid)], before_ids)

            live = self.app.chat_manager.get(sid)
            assert live is not None
            with live._adapter_lifecycle_lock:
                live._stop_adapter_unlocked()
            live.update_record_fields(broadcast=False, provider_session_id="thr_resume_fail")
            anchored_user = self.app.store.append_chat_message(
                session_id=sid,
                role="user",
                kind="text",
                content="Turn three with anchor",
                metadata={"turn_id": "turn_3"},
                status="done",
            )
            before_resume_fail_ids = [m.id for m in self.app.store.list_chat_messages(sid)]
            log_count_before = len(log_file.read_text(encoding="utf-8").splitlines())

            st_rw_resume_fail, _, rw_resume_err = self.request(
                "POST",
                f"/api/sessions/{sid}/rewind",
                body={"message_id": anchored_user.id},
            )
            self.assertEqual(st_rw_resume_fail, 400)
            self.assertIn("turn anchor", rw_resume_err["error"].lower())
            self.assertEqual(live.record.provider_session_id, "thr_resume_fail")
            self.assertEqual([m.id for m in self.app.store.list_chat_messages(sid)], before_resume_fail_ids)

            new_rpcs = [
                json.loads(line)
                for line in log_file.read_text(encoding="utf-8").splitlines()[log_count_before:]
                if line
            ]
            self.assertTrue(any(r.get("method") == "thread/resume" for r in new_rpcs))
            self.assertFalse(any(r.get("method") == "thread/start" for r in new_rpcs))
        finally:
            ws_chat.close()
            self.request("DELETE", f"/api/sessions/{sid}")


class TestV4AttachmentsAndReviewFixes(V2BackendTestBase):
    _SAMPLE_PNG = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
        b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    _SAMPLE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
    _SAMPLE_WEBP = b"RIFF\x1a\x00\x00\x00WEBPVP8 \x0e\x00\x00\x000\x01\x00\x9d\x01*\x01\x00\x01\x00\x00"
    _SAMPLE_GIF = b"GIF89a\x01\x00\x01\x00\x00\x00\x00;"

    def test_image_attachment_upload_validation_serving_and_cleanup(self) -> None:
        _create_mock_claude(self.fake_bin, self.tmp_dir / "cl_att_crud.jsonl")
        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude"},
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        png_b64 = base64.b64encode(self._SAMPLE_PNG).decode("ascii")
        st_up, _, up_body = self.request(
            "POST",
            f"/api/sessions/{sid}/attachments",
            body={"filename": "../dir/shot.png", "media_type": "image/png", "data_base64": png_b64},
        )
        self.assertEqual(st_up, 201)
        att = up_body["attachment"]
        att_id = att["id"]
        self.assertEqual(att["session_id"], sid)
        self.assertEqual(att["filename"], "shot.png")
        self.assertEqual(att["media_type"], "image/png")
        self.assertEqual(att["size"], len(self._SAMPLE_PNG))
        self.assertEqual(att["url"], f"/api/attachments/{att_id}")
        self.assertNotIn("disk_path", att)

        db_att = self.app.store.get_attachment(att_id)
        self.assertIsNotNone(db_att)
        assert db_att is not None
        disk_file = Path(db_att.disk_path)
        self.assertTrue(disk_file.is_file())
        self.assertEqual(stat.S_IMODE(disk_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(disk_file.parent.stat().st_mode), 0o700)

        st_unauth, _, _ = self.request_bytes("GET", f"/api/attachments/{att_id}", auth=False)
        self.assertEqual(st_unauth, 401)

        st_get, hdrs, raw_bytes = self.request_bytes("GET", f"/api/attachments/{att_id}", auth=True)
        self.assertEqual(st_get, 200)
        self.assertEqual(raw_bytes, self._SAMPLE_PNG)
        self.assertEqual(hdrs.get("content-type"), "image/png")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs.get("cache-control"), "private, max-age=3600")

        st_bad_mime, _, _ = self.request(
            "POST",
            f"/api/sessions/{sid}/attachments",
            body={"media_type": "image/svg+xml", "data_base64": base64.b64encode(b"<svg/>").decode("ascii")},
        )
        self.assertEqual(st_bad_mime, 400)

        st_bad_magic, _, _ = self.request(
            "POST",
            f"/api/sessions/{sid}/attachments",
            body={
                "media_type": "image/png",
                "data_base64": base64.b64encode(self._SAMPLE_JPEG).decode("ascii"),
            },
        )
        self.assertEqual(st_bad_magic, 400)

        st_bad_b64, _, _ = self.request(
            "POST",
            f"/api/sessions/{sid}/attachments",
            body={"media_type": "image/png", "data_base64": "%%%not-base64%%%"},
        )
        self.assertEqual(st_bad_b64, 400)

        st_webp, _, webp_body = self.request(
            "POST",
            f"/api/sessions/{sid}/attachments",
            body={"media_type": "image/webp", "data_base64": base64.b64encode(self._SAMPLE_WEBP).decode("ascii")},
        )
        self.assertEqual(st_webp, 201)
        webp_id = webp_body["attachment"]["id"]
        webp_path = Path(self.app.store.get_attachment(webp_id).disk_path)
        self.assertTrue(webp_path.is_file())

        st_del_att, _, del_att = self.request("DELETE", f"/api/attachments/{att_id}")
        self.assertEqual(st_del_att, 200)
        self.assertTrue(del_att["ok"])
        self.assertFalse(disk_file.exists())
        st_missing, _, _ = self.request_bytes("GET", f"/api/attachments/{att_id}")
        self.assertEqual(st_missing, 404)

        st_del_sess, _, _ = self.request("DELETE", f"/api/sessions/{sid}")
        self.assertEqual(st_del_sess, 200)
        self.assertFalse(webp_path.exists())
        self.assertIsNone(self.app.store.get_attachment(webp_id))

        mem_app = OrcaApp(db_path=":memory:", static_dir=str(self.static_dir), auth_required=False, quiet=True)
        temp_att_dir = mem_app.attachments_dir
        self.assertTrue(temp_att_dir.is_dir())
        mem_app.close()
        self.assertFalse(temp_att_dir.exists())

    def test_claude_send_steer_and_image_only_with_attachments(self) -> None:
        log_file = self.tmp_dir / "claude_img_log.jsonl"
        _create_mock_claude(self.fake_bin, log_file)

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude"},
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        status, _, other = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude"},
        )
        self.assertEqual(status, 201)
        other_sid = other["session"]["id"]

        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws_chat.recv_json(timeout=3.0)
            png_b64 = base64.b64encode(self._SAMPLE_PNG).decode("ascii")
            gif_b64 = base64.b64encode(self._SAMPLE_GIF).decode("ascii")

            _, _, up1 = self.request(
                "POST",
                f"/api/sessions/{sid}/attachments",
                body={"filename": "dashboard.png", "media_type": "image/png", "data_base64": png_b64},
            )
            att1_id = up1["attachment"]["id"]

            _, _, up2 = self.request(
                "POST",
                f"/api/sessions/{sid}/attachments",
                body={"filename": "spinner.gif", "media_type": "image/gif", "data_base64": gif_b64},
            )
            att2_id = up2["attachment"]["id"]

            _, _, up_other = self.request(
                "POST",
                f"/api/sessions/{other_sid}/attachments",
                body={"filename": "other.png", "media_type": "image/png", "data_base64": png_b64},
            )
            other_att_id = up_other["attachment"]["id"]

            st_cross, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "Cross session", "attachment_ids": [other_att_id]},
            )
            self.assertEqual(st_cross, 400)

            st_too_many, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "Too many", "attachment_ids": [att1_id] * 7},
            )
            self.assertEqual(st_too_many, 400)

            st_img_only, _, sent_img_only = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "", "attachment_ids": [att1_id]},
            )
            self.assertEqual(st_img_only, 202)
            self.assertEqual(sent_img_only["session"]["title"], "Image: dashboard.png")
            self.assertEqual(len(sent_img_only["message"]["metadata"]["attachments"]), 1)
            self.assertNotIn("disk_path", sent_img_only["message"]["metadata"]["attachments"][0])
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )

            st_steer_wait, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "STEER_WAIT inspect screenshot", "attachment_ids": [att1_id]},
            )
            self.assertEqual(st_steer_wait, 202)
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "message_delta" and "Working on:" in msg.get("delta", ""),
                timeout=5.0,
            )

            st_steer, _, steered = self.request(
                "POST",
                f"/api/sessions/{sid}/steer",
                body={"text": "Check animation", "attachment_ids": [att2_id]},
            )
            self.assertEqual(st_steer, 202)
            self.assertTrue(steered["message"]["metadata"]["steered"])
            self.assertEqual(steered["message"]["metadata"]["attachments"][0]["id"], att2_id)
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )

            log_entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            user_stdins = [e["msg"] for e in log_entries if e["kind"] == "stdin" and e["msg"].get("type") == "user"]
            self.assertEqual(
                user_stdins[0]["message"]["content"],
                [
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": "image/png", "data": png_b64},
                    }
                ],
            )
            self.assertEqual(
                user_stdins[1]["message"]["content"],
                [
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": "image/png", "data": png_b64},
                    },
                    {"type": "text", "text": "STEER_WAIT inspect screenshot"},
                ],
            )
            steer_entry = next(e["msg"] for e in log_entries if e["kind"] == "steer_stdin")
            self.assertEqual(
                steer_entry["message"]["content"],
                [
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": "image/gif", "data": gif_b64},
                    },
                    {"type": "text", "text": "Check animation"},
                ],
            )
        finally:
            ws_chat.close()
            self.request("DELETE", f"/api/sessions/{sid}")
            self.request("DELETE", f"/api/sessions/{other_sid}")

    def test_codex_app_server_and_exec_image_attachments(self) -> None:
        log_file = self.tmp_dir / "codex_img_log.jsonl"
        _create_mock_codex_app_server(self.fake_bin, log_file)

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "codex"},
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws_chat.recv_json(timeout=3.0)
            png_b64 = base64.b64encode(self._SAMPLE_PNG).decode("ascii")
            _, _, up1 = self.request(
                "POST",
                f"/api/sessions/{sid}/attachments",
                body={"filename": "diagram.png", "media_type": "image/png", "data_base64": png_b64},
            )
            att1_id = up1["attachment"]["id"]
            att1_record = self.app.store.get_attachment(att1_id)
            assert att1_record is not None

            st_img, _, sent_img = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "", "attachment_ids": [att1_id]},
            )
            self.assertEqual(st_img, 202)
            self.assertEqual(sent_img["session"]["title"], "Image: diagram.png")
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )

            st_wait, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "STEER_WAIT review diagram", "attachment_ids": [att1_id]},
            )
            self.assertEqual(st_wait, 202)
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "message_delta" and "Running long task" in msg.get("delta", ""),
                timeout=5.0,
            )

            ws_chat.send_json({"type": "steer", "text": "Check colors", "attachment_ids": [att1_id]})
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )

            log_entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            turn_starts = [e["msg"] for e in log_entries if e["kind"] == "rpc" and e["msg"].get("method") == "turn/start"]
            self.assertEqual(
                turn_starts[0]["params"]["input"],
                [{"type": "localImage", "path": att1_record.disk_path}],
            )
            self.assertEqual(
                turn_starts[1]["params"]["input"],
                [
                    {"type": "text", "text": "STEER_WAIT review diagram"},
                    {"type": "localImage", "path": att1_record.disk_path},
                ],
            )
            steer_rpc = next(e["msg"] for e in log_entries if e["kind"] == "rpc" and e["msg"].get("method") == "turn/steer")
            self.assertEqual(
                steer_rpc["params"]["input"],
                [
                    {"type": "text", "text": "Check colors"},
                    {"type": "localImage", "path": att1_record.disk_path},
                ],
            )

            live = self.app.chat_manager.get(sid)
            assert live is not None
            exec_adapter = CodexExecAdapter(live)
            exec_argv = exec_adapter._build_argv(attachments=[att1_record])
            self.assertIn("--image", exec_argv)
            img_idx = exec_argv.index("--image")
            self.assertEqual(exec_argv[img_idx + 1], att1_record.disk_path)
        finally:
            ws_chat.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_review_regressions_concurrency_rollback_resolved_model_interrupt_and_refresh(self) -> None:
        log_file = self.tmp_dir / "claude_review_log.jsonl"
        _create_mock_claude(self.fake_bin, log_file)

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude"},
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws_chat.recv_json(timeout=3.0)
            st_send, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "NEED_APPROVAL refactor"},
            )
            self.assertEqual(st_send, 202)
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "needs_input",
                timeout=6.0,
            )

            msgs_before = self.app.store.list_chat_messages(sid)
            st_409, _, err_409 = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "Concurrent while needs_input"},
            )
            self.assertEqual(st_409, 409)
            self.assertIn("already in progress", err_409["error"].lower())
            self.assertEqual(
                [m.id for m in self.app.store.list_chat_messages(sid)],
                [m.id for m in msgs_before],
            )

            st_intr, _, _ = self.request("POST", f"/api/sessions/{sid}/interrupt", body={})
            self.assertEqual(st_intr, 200)
            after_intr_evs = self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )
            self.assertTrue(
                any(e.get("type") == "approval_resolved" and e.get("decision") == "deny" for e in after_intr_evs)
            )

            log_entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            appr_reply = next(e for e in log_entries if e["kind"] == "approval_reply")
            self.assertEqual(appr_reply["msg"]["response"]["response"]["behavior"], "deny")
            self.assertEqual(appr_reply["msg"]["response"]["response"]["message"], "Interrupted by user")

            _, _, state = self.request("GET", f"/api/sessions/{sid}/messages")
            self.assertEqual(state["session"]["model"], "")
            self.assertEqual(state["session"]["resolved_model"], "claude-sonnet-4-6")
            self.assertEqual(state["pending_approvals"], [])

            st_git_upper, _, _ = self.request("GET", f"/api/worktrees/{self.wt_id}/file?path=.GIT/config")
            self.assertEqual(st_git_upper, 403)
            st_git_put, _, _ = self.request(
                "PUT",
                f"/api/worktrees/{self.wt_id}/file",
                body={"path": ".GiT/config", "content": "x"},
            )
            self.assertEqual(st_git_put, 403)
        finally:
            ws_chat.close()
            self.request("DELETE", f"/api/sessions/{sid}")

        class _FailingAdapter(_BaseChatAdapter):
            def is_alive(self) -> bool:
                return True

            def start(self) -> None:
                pass

            def send_user_message(
                self,
                text: str,
                user_msg_id: Optional[str] = None,
                attachments: Optional[List[Any]] = None,
            ) -> None:
                raise RuntimeError("boom write failed")

        fail_sess = self.app.chat_manager.create_session(
            worktree_id=self.wt_id,
            cwd=str(self.repo_dir),
            agent_type="claude",
            check_binary=False,
        )
        self.app.store.create_session(fail_sess.record)
        try:
            fail_sess._adapter = _FailingAdapter()
            with self.assertRaises(RuntimeError):
                fail_sess.send_user_message("Should rollback completely")
            self.assertEqual(self.app.store.list_chat_messages(fail_sess.record.id), [])
            self.assertEqual(fail_sess.status, SessionStatus.IDLE)
        finally:
            self.app.chat_manager.terminate_session(fail_sess.record.id)
            self.app.store.delete_session(fail_sess.record.id)

        _write_executable(
            self.fake_bin / "claude",
            """#!/usr/bin/python3
import sys
if sys.argv[1:] == ["--version"]:
    print("2.1.400 (Claude Code)", flush=True)
    sys.exit(0)
sys.exit(1)
""",
        )
        st_h1, _, h1 = self.request("GET", "/api/health?refresh=1")
        self.assertEqual(st_h1, 200)
        self.assertEqual(h1["available_models"]["claude"], [])

        _write_executable(
            self.fake_bin / "claude",
            """#!/usr/bin/python3
import json, os, sys
if sys.argv[1:] == ["--version"]:
    print("2.1.401 (Claude Code)", flush=True)
    sys.exit(0)
raw = sys.stdin.readline()
req = json.loads(raw)
payload = json.dumps({
    "type": "control_response",
    "response": {
        "subtype": "success",
        "request_id": req.get("request_id", ""),
        "response": {
            "models": [
                {
                    "value": "opus",
                    "displayName": "Opus",
                    "resolvedModel": "claude-opus-5-5",
                    "supportedEffortLevels": ["high"],
                }
            ]
        },
    },
}) + "\\n"
os.write(1, payload.encode("utf-8"))
sys.stdin.read()
""",
        )
        dup_sess = self.app.chat_manager.create_session(
            worktree_id=self.wt_id,
            cwd=str(self.repo_dir),
            agent_type="claude",
            model="claude-opus-5-5",
            check_binary=False,
        )
        self.app.store.create_session(dup_sess.record)
        try:
            st_h2, _, h2 = self.request("GET", "/api/health?refresh=1")
            self.assertEqual(st_h2, 200)
            claude_ids = [m["id"] for m in h2["available_models"]["claude"]]
            self.assertIn("opus", claude_ids)
            self.assertNotIn("claude-opus-5-5", claude_ids)
            self.assertIn("2.1.401", h2["cli_capabilities"]["claude"]["version"])
        finally:
            self.app.chat_manager.terminate_session(dup_sess.record.id)
            self.app.store.delete_session(dup_sess.record.id)

        st_wt, _, wt_body = self.request(
            "POST",
            f"/api/repos/{self.repo_id}/worktrees",
            body={"branch": "stale-wt-branch"},
        )
        self.assertEqual(st_wt, 201)
        stale_wt = wt_body["worktree"]
        st_stale_s, _, stale_s_body = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": stale_wt["id"], "agent_type": "claude"},
        )
        self.assertEqual(st_stale_s, 201)
        stale_sid = stale_s_body["session"]["id"]
        stale_live = self.app.chat_manager.get(stale_sid)
        assert stale_live is not None
        subprocess.run(
            ["git", "worktree", "remove", "--force", stale_wt["path"]],
            cwd=str(self.repo_dir),
            check=True,
            capture_output=True,
        )
        st_repos, _, _ = self.request("GET", "/api/repos")
        self.assertEqual(st_repos, 200)
        self.assertEqual(stale_live.status, SessionStatus.EXITED)
        self.assertIsNone(self.app.chat_manager.get(stale_sid))

    def test_dynamic_slash_commands_and_codex_skills_endpoint(self) -> None:
        _write_executable(
            self.fake_bin / "claude",
            """#!/usr/bin/python3
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("type") == "control_request" and msg.get("request", {}).get("subtype") == "initialize":
        resp = {
            "type": "control_response",
            "response": {
                "subtype": "success",
                "request_id": msg.get("request_id"),
                "response": {
                    "commands": [
                        {"name": "compact", "description": "Free up context", "argumentHint": "", "builtin": True},
                        {"name": "code-review", "description": "Review diff", "argumentHint": "[--fix]", "aliases": ["review"], "builtin": True},
                        {"name": "__internal_hidden", "description": "Internal", "builtin": True},
                        {"name": "agents", "description": "(removed) Old command", "builtin": True},
                    ]
                },
            },
        }
        sys.stdout.write(json.dumps(resp) + "\\n")
        sys.stdout.flush()
        break
""",
        )
        _write_executable(
            self.fake_bin / "codex",
            """#!/usr/bin/python3
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {}}) + "\\n")
        sys.stdout.flush()
    elif method == "skills/list":
        sys.stdout.write(json.dumps({
            "jsonrpc": "2.0",
            "id": msg["id"],
            "result": {
                "data": [{
                    "cwd": (msg.get("params", {}).get("cwds") or [""])[0],
                    "skills": [
                        {"name": "verify-app", "description": "Verify app end to end", "scope": "repo", "enabled": True},
                        {"name": "disabled-skill", "description": "Hidden", "scope": "user", "enabled": False},
                        {"name": "docs:write", "description": "Full docs", "interface": {"displayName": "Docs", "shortDescription": "Edit docs"}, "scope": "user", "enabled": True},
                    ],
                }]
            },
        }) + "\\n")
        sys.stdout.flush()
        break
""",
        )

        st_c, _, body_c = self.request(
            "POST", "/api/sessions", body={"worktree_id": self.wt_id, "agent_type": "claude"}
        )
        self.assertEqual(st_c, 201)
        sid_claude = body_c["session"]["id"]

        st_x, _, body_x = self.request(
            "POST", "/api/sessions", body={"worktree_id": self.wt_id, "agent_type": "codex"}
        )
        self.assertEqual(st_x, 201)
        sid_codex = body_x["session"]["id"]

        st_s, _, body_s = self.request(
            "POST",
            "/api/sessions",
            body={
                "worktree_id": self.wt_id,
                "agent_type": "shell",
                "command": "/usr/bin/python3 -c 'import time; time.sleep(5)'",
            },
        )
        self.assertEqual(st_s, 201)
        sid_shell = body_s["session"]["id"]

        try:
            st1, _, res_claude = self.request("GET", f"/api/sessions/{sid_claude}/commands?refresh=1")
            self.assertEqual(st1, 200)
            self.assertEqual(res_claude["agent_type"], "claude")
            names_c = [c["name"] for c in res_claude["commands"]]
            self.assertEqual(names_c, ["compact", "code-review"])
            self.assertEqual(res_claude["commands"][1]["insert_text"], "/code-review")
            self.assertEqual(res_claude["commands"][1]["aliases"], ["review"])
            self.assertEqual(res_claude["commands"][1]["argument_hint"], "[--fix]")

            st2, _, res_codex = self.request("GET", f"/api/sessions/{sid_codex}/commands?refresh=1")
            self.assertEqual(st2, 200)
            self.assertEqual(res_codex["agent_type"], "codex")
            names_x = [c["name"] for c in res_codex["commands"]]
            self.assertEqual(names_x, ["verify-app", "docs:write"])
            self.assertEqual(res_codex["commands"][0]["insert_text"], "$verify-app")
            self.assertEqual(res_codex["commands"][1]["description"], "Edit docs")
            self.assertEqual(res_codex["commands"][1]["aliases"], ["Docs"])

            st3, _, res_shell = self.request("GET", f"/api/sessions/{sid_shell}/commands")
            self.assertEqual(st3, 200)
            self.assertEqual(res_shell["commands"], [])

            st4, _, _ = self.request("GET", "/api/sessions/does-not-exist/commands")
            self.assertEqual(st4, 404)
        finally:
            self.request("DELETE", f"/api/sessions/{sid_claude}")
            self.request("DELETE", f"/api/sessions/{sid_codex}")
            self.request("DELETE", f"/api/sessions/{sid_shell}")

    def test_claude_and_codex_turn_end_fork_with_attachment_cloning(self) -> None:
        claude_log = self.tmp_dir / "fork_claude_log.jsonl"
        _write_executable(
            self.fake_bin / "claude",
            f"""#!/usr/bin/python3
import json, sys
log_path = {str(claude_log)!r}
argv = sys.argv[1:]
is_fork = "--fork-session" in argv
sid = "claude-forked-sid-999" if is_fork else "claude-parent-sid-111"
with open(log_path, "a", encoding="utf-8") as lf:
    lf.write(json.dumps({{"kind": "argv", "argv": argv}}) + "\\n")
sys.stdout.write(json.dumps({{"type": "system", "subtype": "init", "session_id": sid, "model": "claude-sonnet-4-6"}}) + "\\n")
sys.stdout.flush()
turn = 0
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    if msg.get("type") == "user":
        turn += 1
        uid = f"asst-uuid-{{sid}}-{{turn}}"
        sys.stdout.write(json.dumps({{
            "type": "assistant",
            "uuid": uid,
            "message": {{"role": "assistant", "content": [{{"type": "text", "text": f"Reply {{turn}} from {{sid}}"}}]}},
        }}) + "\\n")
        sys.stdout.write(json.dumps({{
            "type": "result",
            "subtype": "success",
            "session_id": sid,
            "duration_ms": 100,
        }}) + "\\n")
        sys.stdout.flush()
""",
        )

        st_c, _, body_c = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude", "title": "Main Analysis"},
        )
        self.assertEqual(st_c, 201)
        parent_id = body_c["session"]["id"]

        png_b64 = base64.b64encode(self._SAMPLE_PNG).decode("ascii")
        st_att, _, att_body = self.request(
            "POST",
            f"/api/sessions/{parent_id}/attachments",
            body={"filename": "arch.png", "media_type": "image/png", "data_base64": png_b64},
        )
        self.assertEqual(st_att, 201)
        parent_att_id = att_body["attachment"]["id"]

        ws_parent = RawWSClient(self.host, self.port, f"/ws/chat/{parent_id}?token={self.auth_token}")
        self.assertEqual(ws_parent.status_code, 101)
        fork1_id = ""
        fork_latest_id = ""
        try:
            self.drain_until(ws_parent, lambda m, _: m.get("type") == "snapshot")
            st_m1, _, m1_body = self.request(
                "POST",
                f"/api/sessions/{parent_id}/messages",
                body={"text": "Turn 1 prompt", "attachment_ids": [parent_att_id]},
            )
            self.assertEqual(st_m1, 202)
            u1_id = m1_body["message"]["id"]
            self.drain_until(ws_parent, lambda m, _: m.get("type") == "status" and m.get("status") == "idle")

            st_m2, _, m2_body = self.request(
                "POST",
                f"/api/sessions/{parent_id}/messages",
                body={"text": "Turn 2 prompt"},
            )
            self.assertEqual(st_m2, 202)
            u2_id = m2_body["message"]["id"]
            self.drain_until(ws_parent, lambda m, _: m.get("type") == "status" and m.get("status") == "idle")

            st_f1, _, f1_body = self.request(
                "POST",
                f"/api/sessions/{parent_id}/fork",
                body={"turn_message_id": u1_id},
            )
            self.assertEqual(st_f1, 201)
            fork1 = f1_body["session"]
            fork1_id = fork1["id"]
            self.assertEqual(fork1["title"], "Main Analysis (Fork)")
            self.assertEqual(fork1["fork_parent_session_id"], parent_id)
            self.assertEqual(fork1["pending_fork_session_id"], "claude-parent-sid-111")
            self.assertEqual(fork1["pending_fork_resume_at"], "asst-uuid-claude-parent-sid-111-1")

            f1_msgs = f1_body["messages"]
            f1_user_texts = [m["content"] for m in f1_msgs if m["role"] == "user"]
            self.assertEqual(f1_user_texts, ["Turn 1 prompt"])
            self.assertTrue(any("Reply 1" in m["content"] for m in f1_msgs if m["role"] == "assistant"))
            self.assertFalse(any("Turn 2" in m["content"] for m in f1_msgs))

            cloned_atts = f1_msgs[0]["metadata"]["attachments"]
            self.assertEqual(len(cloned_atts), 1)
            cloned_att_id = cloned_atts[0]["id"]
            self.assertNotEqual(cloned_att_id, parent_att_id)

            st_fl, _, fl_body = self.request(
                "POST",
                f"/api/sessions/{parent_id}/fork",
                body={"turn_message_id": u2_id},
            )
            self.assertEqual(st_fl, 201)
            fork_latest = fl_body["session"]
            fork_latest_id = fork_latest["id"]
            self.assertEqual(fork_latest["pending_fork_session_id"], "claude-parent-sid-111")
            self.assertEqual(fork_latest["pending_fork_resume_at"], "")
            self.assertEqual(
                [m["content"] for m in fl_body["messages"] if m["role"] == "user"],
                ["Turn 1 prompt", "Turn 2 prompt"],
            )

            ws_parent.close()
            st_del_p, _, _ = self.request("DELETE", f"/api/sessions/{parent_id}")
            self.assertEqual(st_del_p, 200)
            st_get_att, _, raw_att = self.request_bytes("GET", f"/api/attachments/{cloned_att_id}", auth=True)
            self.assertEqual(st_get_att, 200)
            self.assertEqual(raw_att, self._SAMPLE_PNG)

            ws_fork1 = RawWSClient(self.host, self.port, f"/ws/chat/{fork1_id}?token={self.auth_token}")
            self.assertEqual(ws_fork1.status_code, 101)
            try:
                self.drain_until(ws_fork1, lambda m, _: m.get("type") == "snapshot")
                st_fm, _, _ = self.request(
                    "POST",
                    f"/api/sessions/{fork1_id}/messages",
                    body={"text": "Follow-up in fork 1"},
                )
                self.assertEqual(st_fm, 202)
                self.drain_until(ws_fork1, lambda m, _: m.get("type") == "status" and m.get("status") == "idle")
            finally:
                ws_fork1.close()

            fork_entries = [json.loads(l) for l in claude_log.read_text(encoding="utf-8").splitlines() if l]
            fork_argv = fork_entries[-1]["argv"]
            self.assertIn("--fork-session", fork_argv)
            self.assertIn("--resume", fork_argv)
            self.assertIn("claude-parent-sid-111", fork_argv)
            self.assertIn("--resume-session-at", fork_argv)
            self.assertIn("asst-uuid-claude-parent-sid-111-1", fork_argv)

            updated_fork1 = self.app.store.get_session(fork1_id)
            assert updated_fork1 is not None
            self.assertEqual(updated_fork1.provider_session_id, "claude-forked-sid-999")
            self.assertEqual(updated_fork1.pending_fork_session_id, "")
            self.assertEqual(updated_fork1.pending_fork_resume_at, "")
        finally:
            try:
                ws_parent.close()
            except Exception:
                pass
            if fork1_id:
                self.request("DELETE", f"/api/sessions/{fork1_id}")
            if fork_latest_id:
                self.request("DELETE", f"/api/sessions/{fork_latest_id}")

        codex_log = self.tmp_dir / "fork_codex_log.jsonl"
        _write_executable(
            self.fake_bin / "codex",
            f"""#!/usr/bin/python3
import json, sys
log_path = {str(codex_log)!r}
turn_n = 0
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": req_id, "result": {{}}}}) + "\\n")
        sys.stdout.flush()
    elif method == "thread/start":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": req_id, "result": {{"thread": {{"id": "codex-thr-parent"}}}}}}) + "\\n")
        sys.stdout.flush()
    elif method == "turn/start":
        turn_n += 1
        tid = f"codex-turn-{{turn_n}}"
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": req_id, "result": {{"turn": {{"id": tid}}}}}}) + "\\n")
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {{"itemId": f"item-{{turn_n}}", "delta": f"Codex reply {{turn_n}}"}}}}) + "\\n")
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"turn": {{"id": tid, "status": "completed"}}}}}}) + "\\n")
        sys.stdout.flush()
    elif method == "thread/fork":
        params = msg.get("params") or {{}}
        with open(log_path, "a", encoding="utf-8") as lf:
            lf.write(json.dumps(params) + "\\n")
        new_id = "codex-thr-fork-mid" if params.get("lastTurnId") else "codex-thr-fork-end"
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": req_id, "result": {{"thread": {{"id": new_id}}}}}}) + "\\n")
        sys.stdout.flush()
""",
        )

        st_cx, _, cx_body = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "codex", "title": "Codex Main"},
        )
        self.assertEqual(st_cx, 201)
        cx_parent_id = cx_body["session"]["id"]
        ws_cx = RawWSClient(self.host, self.port, f"/ws/chat/{cx_parent_id}?token={self.auth_token}")
        self.assertEqual(ws_cx.status_code, 101)
        cx_fork_mid_id = ""
        cx_fork_end_id = ""
        try:
            self.drain_until(ws_cx, lambda m, _: m.get("type") == "snapshot")
            _, _, cm1 = self.request("POST", f"/api/sessions/{cx_parent_id}/messages", body={"text": "Codex T1"})
            self.drain_until(ws_cx, lambda m, _: m.get("type") == "status" and m.get("status") == "idle")
            _, _, cm2 = self.request("POST", f"/api/sessions/{cx_parent_id}/messages", body={"text": "Codex T2"})
            self.drain_until(ws_cx, lambda m, _: m.get("type") == "status" and m.get("status") == "idle")

            st_cfm, _, cfm_body = self.request(
                "POST",
                f"/api/sessions/{cx_parent_id}/fork",
                body={"turn_message_id": cm1["message"]["id"]},
            )
            self.assertEqual(st_cfm, 201)
            cx_fork_mid_id = cfm_body["session"]["id"]
            self.assertEqual(cfm_body["session"]["provider_session_id"], "codex-thr-fork-mid")
            self.assertEqual(
                [m["content"] for m in cfm_body["messages"] if m["role"] == "user"],
                ["Codex T1"],
            )

            st_cfe, _, cfe_body = self.request(
                "POST",
                f"/api/sessions/{cx_parent_id}/fork",
                body={"turn_message_id": cm2["message"]["id"]},
            )
            self.assertEqual(st_cfe, 201)
            cx_fork_end_id = cfe_body["session"]["id"]
            self.assertEqual(cfe_body["session"]["provider_session_id"], "codex-thr-fork-end")
            self.assertEqual(
                [m["content"] for m in cfe_body["messages"] if m["role"] == "user"],
                ["Codex T1", "Codex T2"],
            )

            codex_calls = [json.loads(l) for l in codex_log.read_text(encoding="utf-8").splitlines() if l]
            self.assertEqual(len(codex_calls), 2)
            self.assertEqual(codex_calls[0]["threadId"], "codex-thr-parent")
            self.assertEqual(codex_calls[0]["lastTurnId"], "codex-turn-1")
            self.assertEqual(codex_calls[1]["threadId"], "codex-thr-parent")
            self.assertNotIn("lastTurnId", codex_calls[1])
        finally:
            ws_cx.close()
            self.request("DELETE", f"/api/sessions/{cx_parent_id}")
            if cx_fork_mid_id:
                self.request("DELETE", f"/api/sessions/{cx_fork_mid_id}")
            if cx_fork_end_id:
                self.request("DELETE", f"/api/sessions/{cx_fork_end_id}")

    def test_fork_edge_cases_rewound_claude_missing_checkpoint_and_title_source(self) -> None:
        st_other, _, other_body = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude", "title": "Other Session"},
        )
        self.assertEqual(st_other, 201)
        other_sid = other_body["session"]["id"]

        st_p, _, p_body = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude", "title": "Claude Edge Parent"},
        )
        self.assertEqual(st_p, 201)
        parent_id = p_body["session"]["id"]
        fork_rewound_id = ""
        try:
            st_att, _, foreign_att = self.request(
                "POST",
                f"/api/sessions/{other_sid}/attachments",
                body={
                    "filename": "foreign.png",
                    "media_type": "image/png",
                    "data_base64": base64.b64encode(self._SAMPLE_PNG).decode("ascii"),
                },
            )
            self.assertEqual(st_att, 201)
            foreign_att_id = foreign_att["attachment"]["id"]

            self.app.chat_manager.get_or_load(parent_id).update_record_fields(
                broadcast=False,
                provider_session_id="claude-edge-sid-1",
            )
            u1 = self.app.store.append_chat_message(
                session_id=parent_id,
                role="user",
                kind="message",
                content="Turn 1",
                metadata={"attachments": [{"id": foreign_att_id, "filename": "foreign.png"}]},
            )
            self.app.store.append_chat_message(
                session_id=parent_id,
                role="assistant",
                kind="message",
                content="Reply 1",
                metadata={"provider_uuid": "uuid-turn-1"},
            )
            u2 = self.app.store.append_chat_message(
                session_id=parent_id,
                role="user",
                kind="message",
                content="Turn 2 without uuid",
                metadata={},
            )
            self.app.store.append_chat_message(
                session_id=parent_id,
                role="assistant",
                kind="message",
                content="Interrupted reply 2",
                metadata={},
            )
            u3 = self.app.store.append_chat_message(
                session_id=parent_id,
                role="user",
                kind="message",
                content="Turn 3",
                metadata={},
            )
            self.app.store.append_chat_message(
                session_id=parent_id,
                role="assistant",
                kind="message",
                content="Reply 3",
                metadata={"provider_uuid": "uuid-turn-3"},
            )

            st_bad, _, err_bad = self.request(
                "POST",
                f"/api/sessions/{parent_id}/fork",
                body={"turn_message_id": u2.id},
            )
            self.assertEqual(st_bad, 400)
            self.assertIn("checkpoint", err_bad["error"].lower())

            st_rw, _, _ = self.request(
                "POST",
                f"/api/sessions/{parent_id}/rewind",
                body={"message_id": u2.id},
            )
            self.assertEqual(st_rw, 200)

            st_fk, _, fk_body = self.request(
                "POST",
                f"/api/sessions/{parent_id}/fork",
                body={"turn_message_id": u1.id, "title": "Explicit Fork Name"},
            )
            self.assertEqual(st_fk, 201)
            fork_rewound_id = fk_body["session"]["id"]
            self.assertEqual(fk_body["session"]["pending_fork_session_id"], "claude-edge-sid-1")
            self.assertEqual(fk_body["session"]["pending_fork_resume_at"], "uuid-turn-1")
            self.assertEqual(fk_body["session"]["title"], "Explicit Fork Name")
            stored_fork = self.app.store.get_session(fork_rewound_id)
            assert stored_fork is not None
            self.assertEqual(stored_fork.title_source, "user")
            fork_u1 = next(m for m in fk_body["messages"] if m["role"] == "user")
            self.assertEqual(fork_u1["metadata"].get("attachments"), [])
        finally:
            self.request("DELETE", f"/api/sessions/{other_sid}")
            self.request("DELETE", f"/api/sessions/{parent_id}")
            if fork_rewound_id:
                self.request("DELETE", f"/api/sessions/{fork_rewound_id}")

    def test_session_archive_unarchive_active_guard_and_auto_unarchive_on_send(self) -> None:
        log_file = self.tmp_dir / "archive_claude_log.jsonl"
        _create_mock_claude(self.fake_bin, log_file)

        st_c, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude", "title": "Archivable Chat"},
        )
        self.assertEqual(st_c, 201)
        sid = created["session"]["id"]
        self.assertFalse(created["session"]["archived"])

        ws_events = RawWSClient(self.host, self.port, f"/ws/events?token={self.auth_token}")
        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws_chat.recv_json(timeout=3.0)

            st_bad, _, _ = self.request("PATCH", f"/api/sessions/{sid}", body={"archived": "yes"})
            self.assertEqual(st_bad, 400)

            prev_updated = created["session"]["updated_at"]
            st_ar, _, ar_body = self.request("PATCH", f"/api/sessions/{sid}", body={"archived": True})
            self.assertEqual(st_ar, 200)
            self.assertTrue(ar_body["session"]["archived"])
            self.assertEqual(ar_body["session"]["updated_at"], prev_updated)

            evs = self.drain_until(
                ws_events,
                lambda msg, _: msg.get("type") == "session_updated" and msg["session"]["id"] == sid and msg["session"].get("archived") is True,
                timeout=4.0,
            )
            self.assertTrue(any(e.get("type") == "session_updated" for e in evs))

            st_send, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "STEER_WAIT wake up archived session"},
            )
            self.assertEqual(st_send, 202)
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "message_delta" and "Working on:" in msg.get("delta", ""),
                timeout=5.0,
            )

            live_rec = self.app.store.get_session(sid)
            assert live_rec is not None
            self.assertFalse(live_rec.archived)

            st_conflict, _, err_conflict = self.request("PATCH", f"/api/sessions/{sid}", body={"archived": True})
            self.assertEqual(st_conflict, 409)
            self.assertIn("active", err_conflict["error"].lower())

            st_int, _, _ = self.request("POST", f"/api/sessions/{sid}/interrupt", body={})
            self.assertEqual(st_int, 200)
            self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=6.0,
            )

            st_ar2, _, ar2 = self.request("PATCH", f"/api/sessions/{sid}", body={"archived": True})
            self.assertEqual(st_ar2, 200)
            self.assertTrue(ar2["session"]["archived"])

            st_un, _, un_body = self.request("PATCH", f"/api/sessions/{sid}", body={"archived": False})
            self.assertEqual(st_un, 200)
            self.assertFalse(un_body["session"]["archived"])
        finally:
            ws_chat.close()
            ws_events.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_claude_and_codex_subagent_stream_isolation_and_metadata(self) -> None:
        _write_executable(
            self.fake_bin / "claude",
            """#!/usr/bin/python3
import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "cl-sub-sid", "model": "claude-sonnet-4-6"}) + "\\n")
    sys.stdout.write(json.dumps({
        "type": "assistant",
        "uuid": "main-uuid-call",
        "message": {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "toolu_sub_a", "name": "Agent", "input": {"subagent_type": "Explore", "description": "Inspect auth flow", "model": "claude-haiku-4-5", "prompt": "Check auth"}},
                {"type": "tool_use", "id": "toolu_sub_b", "name": "Task", "input": {"subagent_type": "Reviewer", "description": "Audit store SQL", "prompt": "Audit SQL"}},
            ],
        },
    }) + "\\n")
    sys.stdout.write(json.dumps({"type": "stream_event", "parent_tool_use_id": "toolu_sub_a", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}}) + "\\n")
    sys.stdout.write(json.dumps({"type": "stream_event", "parent_tool_use_id": "toolu_sub_b", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}}) + "\\n")
    sys.stdout.write(json.dumps({"type": "stream_event", "parent_tool_use_id": "toolu_sub_a", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Alpha "}}}) + "\\n")
    sys.stdout.write(json.dumps({"type": "stream_event", "parent_tool_use_id": "toolu_sub_b", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Beta "}}}) + "\\n")
    sys.stdout.write(json.dumps({"type": "stream_event", "parent_tool_use_id": "toolu_sub_a", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "done."}}}) + "\\n")
    sys.stdout.write(json.dumps({"type": "stream_event", "parent_tool_use_id": "toolu_sub_b", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "done."}}}) + "\\n")
    sys.stdout.write(json.dumps({
        "type": "assistant",
        "parent_tool_use_id": "toolu_sub_a",
        "uuid": "sub-uuid-a-should-not-leak",
        "message": {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Alpha done."},
                {"type": "tool_use", "id": "toolu_child_read", "name": "Read", "input": {"file_path": "orca_web/server.py"}},
            ],
        },
    }) + "\\n")
    sys.stdout.write(json.dumps({
        "type": "user",
        "parent_tool_use_id": "toolu_sub_a",
        "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_child_read", "content": "ok"}]},
    }) + "\\n")
    sys.stdout.write(json.dumps({
        "type": "assistant",
        "parent_tool_use_id": "toolu_sub_b",
        "uuid": "sub-uuid-b-should-not-leak",
        "message": {"role": "assistant", "content": [{"type": "text", "text": "Beta done."}]},
    }) + "\\n")
    sys.stdout.write(json.dumps({
        "type": "user",
        "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_sub_a", "content": "Auth looks solid."},
            {"type": "tool_result", "tool_use_id": "toolu_sub_b", "content": "SQL uses parameters."},
        ]},
    }) + "\\n")
    sys.stdout.write(json.dumps({
        "type": "assistant",
        "uuid": "main-uuid-final",
        "message": {"role": "assistant", "content": [{"type": "text", "text": "Both subagents completed cleanly."}]},
    }) + "\\n")
    sys.stdout.write(json.dumps({"type": "result", "subtype": "success", "session_id": "cl-sub-sid", "duration_ms": 1200}) + "\\n")
    sys.stdout.flush()
    break
""",
        )

        st_cl, _, cl_body = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude", "title": "Claude Subagents"},
        )
        self.assertEqual(st_cl, 201)
        cl_sid = cl_body["session"]["id"]
        ws_cl = RawWSClient(self.host, self.port, f"/ws/chat/{cl_sid}?token={self.auth_token}")
        try:
            self.drain_until(ws_cl, lambda m, _: m.get("type") == "snapshot")
            st_m, _, _ = self.request("POST", f"/api/sessions/{cl_sid}/messages", body={"text": "Run two subagents"})
            self.assertEqual(st_m, 202)
            self.drain_until(ws_cl, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)
            _, _, state_cl = self.request("GET", f"/api/sessions/{cl_sid}/messages")
            msgs = state_cl["messages"]

            sub_cards = [m for m in msgs if m["kind"] == "tool_use" and m["metadata"].get("is_subagent")]
            self.assertEqual(len(sub_cards), 2)
            card_a = next(m for m in sub_cards if m["metadata"].get("tool_use_id") == "toolu_sub_a")
            self.assertEqual(card_a["metadata"]["subagent_role"], "Explore")
            self.assertEqual(card_a["metadata"]["subagent_title"], "Inspect auth flow")
            self.assertEqual(card_a["metadata"]["subagent_model"], "claude-haiku-4-5")
            self.assertEqual(card_a["metadata"]["output"], "Auth looks solid.")

            children_a = [m for m in msgs if m["metadata"].get("parent_tool_use_id") == "toolu_sub_a"]
            children_b = [m for m in msgs if m["metadata"].get("parent_tool_use_id") == "toolu_sub_b"]
            self.assertTrue(any(m["kind"] == "text" and m["content"] == "Alpha done." for m in children_a))
            self.assertTrue(any(m["kind"] == "tool_use" and m["metadata"].get("tool_name") == "Read" for m in children_a))
            self.assertTrue(any(m["kind"] == "text" and m["content"] == "Beta done." for m in children_b))
            for ch in children_a + children_b:
                self.assertNotIn("provider_uuid", ch["metadata"])

            main_texts = [
                m for m in msgs
                if m["role"] == "assistant" and m["kind"] == "text" and not m["metadata"].get("parent_tool_use_id")
            ]
            self.assertEqual(len(main_texts), 1)
            self.assertEqual(main_texts[0]["content"], "Both subagents completed cleanly.")
            self.assertEqual(main_texts[0]["metadata"].get("provider_uuid"), "main-uuid-final")
        finally:
            ws_cl.close()
            self.request("DELETE", f"/api/sessions/{cl_sid}")

        _write_executable(
            self.fake_bin / "codex",
            """#!/usr/bin/python3
import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}) + "\\n")
        sys.stdout.flush()
    elif method == "thread/start":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"thread": {"id": "thr_main_1"}}}) + "\\n")
        sys.stdout.flush()
    elif method == "turn/start":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {"id": "turn_main_1"}}}) + "\\n")
        evts = [
            {"jsonrpc": "2.0", "method": "turn/started", "params": {"threadId": "thr_main_1", "turn": {"id": "turn_main_1"}}},
            {"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": "thr_main_1", "item": {"id": "call_spawn_1", "type": "collabAgentToolCall", "tool": "spawnAgent", "prompt": "Audit auth module", "model": "gpt-5", "receiverThreadIds": ["thr_sub_1"], "status": "inProgress"}}},
            {"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_main_1", "item": {"id": "act_1", "type": "subAgentActivity", "agentThreadId": "thr_sub_1", "agentPath": "agents/auditor", "kind": "exploring", "model": "gpt-5"}}},
            {"jsonrpc": "2.0", "method": "turn/started", "params": {"threadId": "thr_sub_1", "turn": {"id": "turn_sub_1"}}},
            {"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_sub_1", "item": {"id": "cmd_1", "type": "commandExecution", "command": "pytest -q", "exitCode": 0, "aggregatedOutput": "ok"}}},
            {"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": "thr_sub_1", "turn": {"id": "turn_sub_1", "status": "completed"}}},
            {"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_main_1", "item": {"id": "call_spawn_1", "type": "collabAgentToolCall", "tool": "spawnAgent", "prompt": "Audit auth module", "model": "gpt-5", "receiverThreadIds": ["thr_sub_1"], "agentsStates": {"thr_sub_1": {"status": "completed", "message": "No auth flaws found."}}, "status": "completed"}}},
            {"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_main_1", "item": {"id": "msg_final", "type": "agentMessage", "text": "Codex coordinator summary."}}},
            {"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": "thr_main_1", "turn": {"id": "turn_main_1", "status": "completed"}}},
        ]
        for ev in evts:
            sys.stdout.write(json.dumps(ev) + "\\n")
        sys.stdout.flush()
""",
        )

        st_cx, _, cx_body = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "codex", "title": "Codex Subagents"},
        )
        self.assertEqual(st_cx, 201)
        cx_sid = cx_body["session"]["id"]
        ws_cx = RawWSClient(self.host, self.port, f"/ws/chat/{cx_sid}?token={self.auth_token}")
        try:
            self.drain_until(ws_cx, lambda m, _: m.get("type") == "snapshot")
            st_m, _, _ = self.request("POST", f"/api/sessions/{cx_sid}/messages", body={"text": "Spawn auditor"})
            self.assertEqual(st_m, 202)
            self.drain_until(ws_cx, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)
            _, _, state_cx = self.request("GET", f"/api/sessions/{cx_sid}/messages")
            msgs = state_cx["messages"]

            empty_texts = [m for m in msgs if m["role"] == "assistant" and m["kind"] == "text" and not m["content"].strip()]
            self.assertEqual(empty_texts, [])

            turn_summaries = [m for m in msgs if m["kind"] == "turn_summary"]
            self.assertEqual(len(turn_summaries), 1)

            spawn_card = next(m for m in msgs if m["kind"] == "tool_use" and m["metadata"].get("is_subagent"))
            self.assertEqual(spawn_card["metadata"]["subagent_role"], "auditor")
            self.assertEqual(spawn_card["metadata"]["subagent_activity"], "exploring")
            self.assertEqual(spawn_card["metadata"]["subagent_model"], "gpt-5")
            self.assertEqual(len(spawn_card["metadata"]["subagent_states"]), 1)
            self.assertIn("No auth flaws found.", spawn_card["metadata"]["output"])

            child_cmds = [m for m in msgs if m["metadata"].get("parent_tool_use_id") == "call_spawn_1"]
            self.assertEqual(len(child_cmds), 1)
            self.assertEqual(child_cmds[0]["metadata"].get("tool_name"), "commandExecution")

            main_texts = [
                m for m in msgs
                if m["role"] == "assistant" and m["kind"] == "text" and not m["metadata"].get("parent_tool_use_id")
            ]
            self.assertEqual([m["content"] for m in main_texts], ["Codex coordinator summary."])
        finally:
            ws_cx.close()
            self.request("DELETE", f"/api/sessions/{cx_sid}")


class TestV5ProtocolOverhaul(V2BackendTestBase):
    def test_claude_ask_user_question_exit_plan_mode_and_allow_session_permissions(self) -> None:
        log_file = self.tmp_dir / "claude_v5_log.jsonl"
        script = f"""#!/usr/bin/python3
import json, sys

LOG = {str(log_file)!r}

def record(entry):
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

if sys.argv[1:] == ["--version"]:
    print("2.1.400 (Claude Code)", flush=True)
    sys.exit(0)

emit({{"type": "system", "subtype": "init", "session_id": "cl_v5_sid", "model": "claude-sonnet-4-6"}})

turn = 0
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    record({{"kind": "stdin", "msg": msg}})
    if msg.get("type") == "control_request":
        continue
    if msg.get("type") != "user":
        continue
    turn += 1
    if turn == 2:
        emit({{
            "type": "result",
            "subtype": "interrupted",
            "is_error": False,
            "duration_ms": 95,
            "session_id": "cl_v5_sid",
        }})
        continue

    emit({{
        "type": "stream_event",
        "event": {{
            "type": "content_block_start",
            "index": 0,
            "content_block": {{"type": "tool_use", "id": "toolu_edit_1", "name": "Edit", "input": {{}}}},
        }},
    }})
    emit({{
        "type": "assistant",
        "uuid": "uuid_v5_1",
        "message": {{
            "role": "assistant",
            "content": [
                {{
                    "type": "tool_use",
                    "id": "toolu_edit_1",
                    "name": "Edit",
                    "input": {{"file_path": "app.py", "old_string": "a\\nb\\n", "new_string": "a\\nc\\nd\\n"}},
                }},
                {{
                    "type": "tool_use",
                    "id": "toolu_todo_1",
                    "name": "TodoWrite",
                    "input": {{
                        "todos": [
                            {{"content": "Step 1", "status": "in_progress", "activeForm": "Doing step 1"}},
                            {{"content": "Step 2", "status": "completed"}},
                        ]
                    }},
                }},
                {{
                    "type": "tool_use",
                    "id": "toolu_mcp_1",
                    "name": "mcp__github__list_issues",
                    "input": {{"repo": "orca-web"}},
                }},
            ],
        }},
    }})

    emit({{
        "type": "control_request",
        "request_id": "req_q_1",
        "request": {{
            "subtype": "can_use_tool",
            "tool_name": "AskUserQuestion",
            "input": {{
                "questions": [
                    {{
                        "header": "Database",
                        "question": "Which DB?",
                        "multiSelect": False,
                        "options": [
                            {{"label": "SQLite", "description": "Local file"}},
                            {{"label": "Postgres", "description": "Server"}},
                        ],
                    }},
                    {{
                        "header": "Features",
                        "question": "Pick features",
                        "multiSelect": True,
                        "options": [
                            {{"label": "Auth", "description": "Token auth"}},
                            {{"label": "Diff", "description": "Diff view"}},
                        ],
                    }},
                ]
            }},
        }},
    }})
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        record({{"kind": "reply", "msg": obj}})
        if obj.get("type") == "control_response" and (obj.get("response") or {{}}).get("request_id") == "req_q_1":
            break

    emit({{
        "type": "control_request",
        "request_id": "req_bash_1",
        "request": {{
            "subtype": "can_use_tool",
            "tool_name": "Bash",
            "input": {{"command": "pytest -q"}},
            "permission_suggestions": [
                {{"type": "addRules", "destination": "userSettings", "rules": [{{"toolName": "Bash", "ruleContent": "pytest:*"}}]}}
            ],
        }},
    }})
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        record({{"kind": "reply", "msg": obj}})
        if obj.get("type") == "control_response" and (obj.get("response") or {{}}).get("request_id") == "req_bash_1":
            break

    emit({{
        "type": "control_request",
        "request_id": "req_plan_1",
        "request": {{
            "subtype": "can_use_tool",
            "tool_name": "ExitPlanMode",
            "input": {{"plan": "1. Refactor\\n2. Test"}},
        }},
    }})
    saw_plan_resp = False
    saw_mode_req = False
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        record({{"kind": "reply", "msg": obj}})
        if obj.get("type") == "control_response" and (obj.get("response") or {{}}).get("request_id") == "req_plan_1":
            saw_plan_resp = True
        if obj.get("type") == "control_request" and (obj.get("request") or {{}}).get("subtype") == "set_permission_mode":
            saw_mode_req = True
        if saw_plan_resp and saw_mode_req:
            break

    emit({{"type": "system", "subtype": "compact_boundary"}})
    emit({{"type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 3, "error": "overloaded"}})
    emit({{"type": "rate_limit_event", "rate_limit_info": {{"status": "allowed_warning"}}}})
    big_output = "Z" * 150000
    emit({{
        "type": "user",
        "message": {{
            "role": "user",
            "content": [
                {{"type": "tool_result", "tool_use_id": "toolu_edit_1", "content": big_output, "is_error": False}}
            ],
        }},
    }})
    emit({{
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "duration_ms": 420,
        "total_cost_usd": 0.0123,
        "num_turns": 2,
        "usage": {{
            "input_tokens": 1200,
            "output_tokens": 300,
            "cache_read_input_tokens": 4000,
            "cache_creation_input_tokens": 500,
        }},
        "modelUsage": {{
            "claude-sonnet-4-6": {{
                "inputTokens": 1200,
                "outputTokens": 300,
                "cacheReadInputTokens": 4000,
                "cacheCreationInputTokens": 500,
                "contextWindow": 200000,
            }}
        }},
        "session_id": "cl_v5_sid",
    }})
"""
        _write_executable(self.fake_bin / "claude", script)

        st, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude", "permission_mode": "read_only"},
        )
        self.assertEqual(st, 201)
        sid = created["session"]["id"]

        ws = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            snap = ws.recv_json(timeout=3.0)
            self.assertEqual(snap["type"], "snapshot")
            self.assertIsNone(snap["context_usage"])
            self.assertEqual(snap["todos"], [])

            st, _, _ = self.request("POST", f"/api/sessions/{sid}/messages", body={"text": "Start plan"})
            self.assertEqual(st, 202)

            evs_q = self.drain_until(
                ws,
                lambda m, _: m.get("type") == "approval_request" and m["approval"]["request_id"] == "req_q_1",
                timeout=6.0,
            )
            self.assertTrue(
                any(
                    e.get("type") == "todos_updated" and len(e.get("todos") or []) == 2
                    for e in evs_q
                )
            )
            q_appr = next(
                e["approval"] for e in evs_q if e.get("type") == "approval_request" and e["approval"]["request_id"] == "req_q_1"
            )
            self.assertEqual(q_appr["kind"], "question")
            self.assertFalse(q_appr["allow_session_supported"])
            self.assertEqual(len(q_appr["questions"]), 2)
            self.assertEqual(q_appr["questions"][0]["question"], "Which DB?")
            self.assertTrue(q_appr["questions"][1]["multi_select"])

            bad_st, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/approvals/req_q_1",
                body={"decision": "allow", "answers": "not-a-dict"},
            )
            self.assertEqual(bad_st, 400)

            ok_st, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/approvals/req_q_1",
                body={"decision": "allow", "answers": {"Which DB?": "SQLite", "Pick features": ["Auth", "Diff"]}},
            )
            self.assertEqual(ok_st, 200)

            evs_bash = self.drain_until(
                ws,
                lambda m, _: m.get("type") == "approval_request" and m["approval"]["request_id"] == "req_bash_1",
                timeout=6.0,
            )
            bash_appr = next(
                e["approval"] for e in evs_bash if e.get("type") == "approval_request" and e["approval"]["request_id"] == "req_bash_1"
            )
            self.assertEqual(bash_appr["kind"], "approval")
            self.assertTrue(bash_appr["allow_session_supported"])

            ok_st, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/approvals/req_bash_1",
                body={"decision": "allow_session"},
            )
            self.assertEqual(ok_st, 200)

            evs_plan = self.drain_until(
                ws,
                lambda m, _: m.get("type") == "approval_request" and m["approval"]["request_id"] == "req_plan_1",
                timeout=6.0,
            )
            plan_appr = next(
                e["approval"] for e in evs_plan if e.get("type") == "approval_request" and e["approval"]["request_id"] == "req_plan_1"
            )
            self.assertEqual(plan_appr["kind"], "plan")
            self.assertEqual(plan_appr["plan_text"], "1. Refactor\n2. Test")
            self.assertFalse(plan_appr["allow_session_supported"])

            ok_st, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/approvals/req_plan_1",
                body={"decision": "allow"},
            )
            self.assertEqual(ok_st, 200)

            evs_end = self.drain_until(
                ws,
                lambda m, _: m.get("type") == "status" and m.get("status") == "idle",
                timeout=6.0,
            )
            ctx_evs = [e for e in evs_end if e.get("type") == "context_usage"]
            self.assertEqual(len(ctx_evs), 1)
            self.assertEqual(ctx_evs[0]["context_usage"]["used_tokens"], 6000)
            self.assertEqual(ctx_evs[0]["context_usage"]["context_window"], 200000)
            self.assertEqual(ctx_evs[0]["context_usage"]["percent"], 3.0)

            _, _, state = self.request("GET", f"/api/sessions/{sid}/messages")
            self.assertEqual(state["session"]["permission_mode"], "full")
            self.assertEqual(state["context_usage"]["used_tokens"], 6000)
            self.assertEqual(len(state["todos"]), 2)
            self.assertEqual(state["todos"][0]["status"], "in_progress")

            msgs = state["messages"]
            edit_msg = next(m for m in msgs if m["kind"] == "tool_use" and m["metadata"].get("tool_name") == "Edit")
            self.assertEqual(edit_msg["metadata"]["additions"], 2)
            self.assertEqual(edit_msg["metadata"]["deletions"], 1)
            self.assertIn("+c", edit_msg["metadata"]["diff"])
            self.assertIn("-b", edit_msg["metadata"]["diff"])
            self.assertTrue(edit_msg["metadata"].get("output_truncated"))
            self.assertLessEqual(len(edit_msg["metadata"]["output"].encode("utf-8")), 131072)

            mcp_msg = next(
                m for m in msgs if m["kind"] == "tool_use" and m["metadata"].get("tool_name") == "mcp__github__list_issues"
            )
            self.assertEqual(mcp_msg["metadata"]["server"], "github")

            notice_kinds = [m["metadata"].get("notice_kind") for m in msgs if m["kind"] == "notice"]
            self.assertIn("compaction", notice_kinds)
            self.assertIn("retry", notice_kinds)
            self.assertIn("rate_limit", notice_kinds)

            ts_msg = next(m for m in msgs if m["kind"] == "turn_summary")
            self.assertEqual(ts_msg["metadata"]["num_turns"], 2)
            self.assertEqual(ts_msg["metadata"]["cache_read_input_tokens"], 4000)
            self.assertEqual(ts_msg["metadata"]["cache_creation_input_tokens"], 500)
            self.assertFalse(ts_msg["metadata"]["is_interrupted"])

            log_entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            replies = [e["msg"] for e in log_entries if e["kind"] == "reply"]

            q_reply = next(
                r for r in replies if r.get("type") == "control_response" and r["response"]["request_id"] == "req_q_1"
            )
            self.assertEqual(q_reply["response"]["response"]["behavior"], "allow")
            self.assertEqual(
                q_reply["response"]["response"]["updatedInput"]["answers"],
                {"Which DB?": "SQLite", "Pick features": "Auth, Diff"},
            )

            bash_reply = next(
                r for r in replies if r.get("type") == "control_response" and r["response"]["request_id"] == "req_bash_1"
            )
            upd_perms = bash_reply["response"]["response"]["updatedPermissions"]
            self.assertEqual(len(upd_perms), 1)
            self.assertEqual(upd_perms[0]["destination"], "session")
            self.assertEqual(upd_perms[0]["type"], "addRules")

            mode_req = next(
                r for r in replies if r.get("type") == "control_request" and r["request"]["subtype"] == "set_permission_mode"
            )
            self.assertEqual(mode_req["request"]["mode"], "bypassPermissions")

            st, _, _ = self.request("POST", f"/api/sessions/{sid}/messages", body={"text": "Second turn"})
            self.assertEqual(st, 202)
            self.drain_until(ws, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)
            _, _, state2 = self.request("GET", f"/api/sessions/{sid}/messages")
            summaries = [m for m in state2["messages"] if m["kind"] == "turn_summary"]
            self.assertEqual(summaries[-1]["content"], "Turn interrupted")
            self.assertTrue(summaries[-1]["metadata"]["is_interrupted"])
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_claude_native_import_pairs_tool_results_without_user_bubbles(self) -> None:
        proj_dir = self.fake_home / ".claude" / "projects" / "demo-repo"
        proj_dir.mkdir(parents=True, exist_ok=True)
        transcript_path = proj_dir / "cl_native_pair_01.jsonl"
        cwd = str(self.repo_dir)
        entries = [
            {
                "type": "user",
                "cwd": cwd,
                "sessionId": "cl_native_pair_01",
                "timestamp": "2026-12-01T10:00:00Z",
                "message": {"role": "user", "content": "Inspect repo"},
            },
            {
                "type": "assistant",
                "cwd": cwd,
                "sessionId": "cl_native_pair_01",
                "uuid": "u_asst_1",
                "timestamp": "2026-12-01T10:00:01Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_imp_1",
                            "name": "Edit",
                            "input": {"file_path": "app.py", "old_string": "x", "new_string": "y"},
                        }
                    ],
                },
            },
            {
                "type": "user",
                "cwd": cwd,
                "sessionId": "cl_native_pair_01",
                "timestamp": "2026-12-01T10:00:02Z",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_imp_1",
                            "content": "File edited ok",
                            "is_error": False,
                        }
                    ],
                },
            },
            {
                "type": "assistant",
                "cwd": cwd,
                "sessionId": "cl_native_pair_01",
                "uuid": "u_asst_2",
                "timestamp": "2026-12-01T10:00:03Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_imp_2",
                            "name": "Bash",
                            "input": {"command": "false"},
                        }
                    ],
                },
            },
            {
                "type": "user",
                "cwd": cwd,
                "sessionId": "cl_native_pair_01",
                "timestamp": "2026-12-01T10:00:04Z",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_imp_2",
                            "content": "exit 1",
                            "is_error": True,
                        },
                        {"type": "text", "text": "Try another way"},
                    ],
                },
            },
            {
                "type": "assistant",
                "cwd": cwd,
                "sessionId": "cl_native_pair_01",
                "uuid": "u_asst_3",
                "timestamp": "2026-12-01T10:00:05Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "Fixed."}]},
            },
        ]
        transcript_path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

        st, _, imported = self.request(
            "POST",
            f"/api/worktrees/{self.wt_id}/native-sessions/import",
            body={"agent_type": "claude", "provider_session_id": "cl_native_pair_01"},
        )
        self.assertEqual(st, 201)
        sid = imported["session"]["id"]
        try:
            _, _, state = self.request("GET", f"/api/sessions/{sid}/messages")
            msgs = state["messages"]
            user_msgs = [m for m in msgs if m["role"] == "user"]
            self.assertEqual([m["content"] for m in user_msgs], ["Inspect repo", "Try another way"])

            tool_msgs = {m["metadata"]["tool_use_id"]: m for m in msgs if m["kind"] == "tool_use"}
            self.assertEqual(tool_msgs["toolu_imp_1"]["metadata"]["output"], "File edited ok")
            self.assertFalse(tool_msgs["toolu_imp_1"]["metadata"]["is_error"])
            self.assertEqual(tool_msgs["toolu_imp_1"]["metadata"]["additions"], 1)
            self.assertEqual(tool_msgs["toolu_imp_1"]["metadata"]["deletions"], 1)
            self.assertEqual(tool_msgs["toolu_imp_1"]["status"], "done")

            self.assertEqual(tool_msgs["toolu_imp_2"]["metadata"]["output"], "exit 1")
            self.assertTrue(tool_msgs["toolu_imp_2"]["metadata"]["is_error"])
            self.assertEqual(tool_msgs["toolu_imp_2"]["status"], "error")
        finally:
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_codex_protocol_user_input_telemetry_plan_streaming_diff_and_notices(self) -> None:
        log_file = self.tmp_dir / "codex_v5_log.jsonl"
        script = f"""#!/usr/bin/python3
import json, sys, time

LOG = {str(log_file)!r}

def record(entry):
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.180.0", flush=True)
    sys.exit(0)
if sys.argv[1:] == ["app-server", "--help"]:
    print("Usage: codex app-server", flush=True)
    sys.exit(0)

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    record({{"kind": "rpc", "msg": msg}})
    method = msg.get("method")
    rpc_id = msg.get("id")
    if method == "initialize":
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"serverInfo": {{"name": "codex"}}}}}})
    elif method == "thread/start":
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"thread": {{"id": "thr_v5_1", "model": "gpt-5.4"}}}}}})
    elif method == "turn/start":
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"turn": {{"id": "turn_v5_1"}}}}}})
        emit({{"jsonrpc": "2.0", "method": "turn/started", "params": {{"threadId": "thr_v5_1", "turn": {{"id": "turn_v5_1"}}}}}})
        emit({{
            "jsonrpc": "2.0",
            "method": "turn/plan/updated",
            "params": {{
                "threadId": "thr_v5_1",
                "explanation": "Executing migration",
                "plan": [
                    {{"step": "Check schema", "status": "completed"}},
                    {{"step": "Run tests", "status": "inProgress"}},
                ],
            }},
        }})
        emit({{"jsonrpc": "2.0", "method": "item/started", "params": {{"threadId": "thr_v5_1", "item": {{"id": "it_plan_1", "type": "plan"}}}}}})
        emit({{"jsonrpc": "2.0", "method": "item/plan/delta", "params": {{"threadId": "thr_v5_1", "itemId": "it_plan_1", "delta": "Step A\\n"}}}})
        emit({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"threadId": "thr_v5_1", "item": {{"id": "it_plan_1", "type": "plan", "text": "Step A\\nStep B"}}}}}})

        emit({{
            "jsonrpc": "2.0",
            "id": 91,
            "method": "item/tool/requestUserInput",
            "params": {{
                "questions": [
                    {{
                        "id": "env",
                        "header": "Target",
                        "question": "Which env?",
                        "isOther": True,
                        "isSecret": False,
                        "options": [{{"label": "dev", "description": "Dev env"}}],
                    }}
                ]
            }},
        }})
        for reply_raw in sys.stdin:
            reply_raw = reply_raw.strip()
            if not reply_raw:
                continue
            reply = json.loads(reply_raw)
            record({{"kind": "reply", "msg": reply}})
            if reply.get("id") == 91:
                break

        emit({{"jsonrpc": "2.0", "method": "item/started", "params": {{"threadId": "thr_v5_1", "item": {{"id": "it_cmd_1", "type": "commandExecution", "command": "echo hi"}}}}}})
        emit({{"jsonrpc": "2.0", "method": "item/commandExecution/outputDelta", "params": {{"threadId": "thr_v5_1", "itemId": "it_cmd_1", "delta": "line1\\n"}}}})
        emit({{"jsonrpc": "2.0", "method": "item/commandExecution/outputDelta", "params": {{"threadId": "thr_v5_1", "itemId": "it_cmd_1", "delta": "line2\\n"}}}})
        emit({{
            "jsonrpc": "2.0",
            "method": "item/completed",
            "params": {{
                "threadId": "thr_v5_1",
                "item": {{
                    "id": "it_cmd_1",
                    "type": "commandExecution",
                    "command": "echo hi",
                    "aggregatedOutput": "line1\\nline2\\n",
                    "exitCode": 0,
                    "status": "completed",
                }},
            }},
        }})

        emit({{
            "jsonrpc": "2.0",
            "method": "item/completed",
            "params": {{
                "threadId": "thr_v5_1",
                "item": {{
                    "id": "it_fc_1",
                    "type": "fileChange",
                    "changes": [
                        {{
                            "path": "a.py",
                            "diff": "--- a/a.py\\n+++ b/a.py\\n@@ -1,2 +1,3 @@\\n keep\\n-old\\n+new1\\n+new2",
                        }}
                    ],
                    "status": "completed",
                }},
            }},
        }})

        emit({{
            "jsonrpc": "2.0",
            "method": "item/completed",
            "params": {{
                "threadId": "thr_v5_1",
                "item": {{
                    "id": "it_ws_1",
                    "type": "webSearch",
                    "query": "python difflib",
                    "results": [{{"title": "Python Docs", "url": "https://docs.python.org"}}],
                }},
            }},
        }})

        emit({{
            "jsonrpc": "2.0",
            "method": "item/completed",
            "params": {{
                "threadId": "thr_v5_1",
                "item": {{
                    "id": "it_mcp_1",
                    "type": "mcpToolCall",
                    "server": "db",
                    "tool": "query",
                    "arguments": {{"sql": "SELECT 1"}},
                    "error": {{"message": "tool boom"}},
                }},
            }},
        }})

        emit({{"jsonrpc": "2.0", "method": "error", "params": {{"willRetry": True, "message": "temporary 503"}}}})
        emit({{"jsonrpc": "2.0", "method": "thread/compacted", "params": {{"threadId": "thr_v5_1"}}}})
        emit({{
            "jsonrpc": "2.0",
            "method": "thread/tokenUsage/updated",
            "params": {{
                "threadId": "thr_v5_1",
                "tokenUsage": {{
                    "last": {{"totalTokens": 50000, "inputTokens": 40000, "outputTokens": 10000}},
                    "modelContextWindow": 200000,
                }},
            }},
        }})
        time.sleep(0.02)
        emit({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"threadId": "thr_v5_1", "turn": {{"id": "turn_v5_1", "status": "interrupted"}}}}}})
"""
        _write_executable(self.fake_bin / "codex", script)

        st, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "codex"},
        )
        self.assertEqual(st, 201)
        sid = created["session"]["id"]

        ws = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            snap = ws.recv_json(timeout=3.0)
            self.assertEqual(snap["type"], "snapshot")

            st, _, _ = self.request("POST", f"/api/sessions/{sid}/messages", body={"text": "Run v5 codex"})
            self.assertEqual(st, 202)

            evs_q = self.drain_until(
                ws,
                lambda m, _: m.get("type") == "approval_request",
                timeout=6.0,
            )
            todo_ev = next(e for e in evs_q if e.get("type") == "todos_updated")
            self.assertEqual(todo_ev["explanation"], "Executing migration")
            self.assertEqual(
                [(t["content"], t["status"]) for t in todo_ev["todos"]],
                [("Check schema", "completed"), ("Run tests", "in_progress")],
            )
            self.assertTrue(any(e.get("type") == "message_delta" and e.get("delta") == "Step A\n" for e in evs_q))

            q_appr = next(e["approval"] for e in evs_q if e.get("type") == "approval_request")
            self.assertEqual(q_appr["kind"], "question")
            self.assertFalse(q_appr["allow_session_supported"])
            self.assertEqual(q_appr["questions"][0]["id"], "env")

            ok_st, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/approvals/{q_appr['request_id']}",
                body={"decision": "allow", "answers": {"env": "dev"}},
            )
            self.assertEqual(ok_st, 200)

            evs_after = self.drain_until(
                ws,
                lambda m, _: m.get("type") == "status" and m.get("status") == "idle",
                timeout=6.0,
            )
            out_deltas = [
                e for e in evs_after if e.get("type") == "message_delta" and e.get("field") == "output"
            ]
            self.assertEqual([e["delta"] for e in out_deltas], ["line1\n", "line2\n"])

            ctx_ev = next(e for e in evs_after if e.get("type") == "context_usage")
            self.assertEqual(ctx_ev["context_usage"]["used_tokens"], 50000)
            self.assertEqual(ctx_ev["context_usage"]["context_window"], 200000)
            self.assertEqual(ctx_ev["context_usage"]["percent"], 25.0)

            _, _, state = self.request("GET", f"/api/sessions/{sid}/messages")
            msgs = state["messages"]
            plan_msg = next(m for m in msgs if m["kind"] == "plan")
            self.assertEqual(plan_msg["content"], "Step A\nStep B")
            self.assertEqual(plan_msg["status"], "done")

            fc_msg = next(m for m in msgs if m["kind"] == "tool_use" and m["metadata"].get("tool_name") == "fileChange")
            self.assertEqual(fc_msg["metadata"]["additions"], 2)
            self.assertEqual(fc_msg["metadata"]["deletions"], 1)
            self.assertIn("+new2", fc_msg["metadata"]["diff"])

            ws_msg = next(m for m in msgs if m["kind"] == "tool_use" and m["metadata"].get("tool_name") == "webSearch")
            self.assertEqual(
                ws_msg["metadata"]["search_results"],
                [{"title": "Python Docs", "url": "https://docs.python.org"}],
            )

            mcp_msg = next(m for m in msgs if m["kind"] == "tool_use" and m["metadata"].get("tool_name") == "query")
            self.assertEqual(mcp_msg["status"], "error")
            self.assertTrue(mcp_msg["metadata"]["is_error"])
            self.assertEqual(mcp_msg["metadata"]["output"], "tool boom")

            notice_kinds = [m["metadata"].get("notice_kind") for m in msgs if m["kind"] == "notice"]
            self.assertIn("retry", notice_kinds)
            self.assertIn("compaction", notice_kinds)

            ts_msg = next(m for m in msgs if m["kind"] == "turn_summary")
            self.assertEqual(ts_msg["content"], "Turn interrupted")
            self.assertTrue(ts_msg["metadata"]["is_interrupted"])
            self.assertIsInstance(ts_msg["metadata"]["duration_ms"], int)
            self.assertGreaterEqual(ts_msg["metadata"]["duration_ms"], 0)
            self.assertEqual(ts_msg["metadata"]["usage"].get("totalTokens"), 50000)

            log_entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            reply_msg = next(e["msg"] for e in log_entries if e["kind"] == "reply")
            self.assertEqual(reply_msg["id"], 91)
            self.assertEqual(reply_msg["result"], {"answers": {"env": {"answers": ["dev"]}}})
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_claude_initialize_probe_dedup_and_utf8_truncation(self) -> None:
        sample = ("你好world" * 4000)
        truncated_text, was_trunc = _truncate_tool_output(sample, max_bytes=100)
        self.assertTrue(was_trunc)
        self.assertLessEqual(len(truncated_text.encode("utf-8")), 100)
        self.assertTrue(sample.endswith(truncated_text))

        short_text, short_trunc = _truncate_tool_output("hello", max_bytes=100)
        self.assertFalse(short_trunc)
        self.assertEqual(short_text, "hello")

        spawn_count_file = self.tmp_dir / "claude_probe_count.txt"
        _write_executable(
            self.fake_bin / "claude",
            f"""#!/usr/bin/python3
import json, sys

with open({str(spawn_count_file)!r}, "a", encoding="utf-8") as fh:
    fh.write("1\\n")

raw = sys.stdin.readline()
req = json.loads(raw)
req_id = req.get("request_id", "")
resp = {{
    "type": "control_response",
    "response": {{
        "subtype": "success",
        "request_id": req_id,
        "response": {{
            "models": [{{"value": "claude-sonnet-4-6", "displayName": "Sonnet 4.6"}}],
            "commands": [{{"name": "compact", "description": "Compact context"}}],
        }},
    }},
}}
sys.stdout.write(json.dumps(resp) + "\\n")
sys.stdout.flush()
sys.stdin.read()
""",
        )

        cmds = discover_slash_commands("claude", cwd=str(self.repo_dir), force_refresh=True)
        self.assertEqual([c["name"] for c in cmds], ["compact"])
        models = discover_available_models(self.app.store, force_refresh=False)
        self.assertTrue(any(m["id"] == "claude-sonnet-4-6" for m in models["claude"]))
        spawns = [line for line in spawn_count_file.read_text(encoding="utf-8").splitlines() if line]
        self.assertEqual(len(spawns), 1)

    def test_adversarial_fixes_pty_archive_conflict_mid_turn_perm_restart_and_answers_validation(self) -> None:
        st_pty, _, created_pty = self.request(
            "POST",
            "/api/sessions",
            body={
                "worktree_id": self.wt_id,
                "agent_type": "custom",
                "mode": "terminal",
                "command": "/usr/bin/python3 -c 'import time; print(\"busy\", flush=True); time.sleep(30)'",
            },
        )
        self.assertEqual(st_pty, 201)
        pty_sid = created_pty["session"]["id"]
        try:
            pty_live = self.app.pty_manager.get(pty_sid)
            assert pty_live is not None
            pty_live.status = SessionStatus.RUNNING
            st_arch, _, arch_body = self.request(
                "PATCH",
                f"/api/sessions/{pty_sid}",
                body={"archived": True},
            )
            self.assertEqual(st_arch, 409)
            self.assertIn("Stop the active session", arch_body["error"])
        finally:
            self.request("DELETE", f"/api/sessions/{pty_sid}")

        spawn_log = self.tmp_dir / "claude_perm_restart.jsonl"
        _write_executable(
            self.fake_bin / "claude",
            f"""#!/usr/bin/python3
import json, os, sys

with open({str(spawn_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"pid": os.getpid(), "argv": sys.argv[1:]}}) + "\\n")

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    if msg.get("type") == "control_request":
        req = msg.get("request") or {{}}
        emit({{"type": "control_response", "response": {{"subtype": "success", "request_id": msg.get("request_id", ""), "response": {{}}}}}})
        continue
    if msg.get("type") == "user":
        emit({{"type": "system", "subtype": "init", "session_id": "cl_perm_restart_1", "model": "claude-sonnet-4-6"}})
        emit({{
            "type": "control_request",
            "request_id": "req_perm_gate",
            "request": {{
                "subtype": "can_use_tool",
                "tool_name": "AskUserQuestion",
                "input": {{"questions": [{{"question": "Ready?", "options": [{{"label": "Yes"}}]}}]}},
            }},
        }})
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if obj.get("type") == "control_response" and (obj.get("response") or {{}}).get("request_id") == "req_perm_gate":
                break
        emit({{"type": "assistant", "uuid": "u_pr_1", "message": {{"content": [{{"type": "text", "text": "Done"}}]}}}})
        emit({{"type": "result", "session_id": "cl_perm_restart_1", "is_error": False}})
""",
        )

        st_cl, _, created_cl = self.request(
            "POST",
            "/api/sessions",
            body={
                "worktree_id": self.wt_id,
                "agent_type": "claude",
                "permission_mode": "full",
            },
        )
        self.assertEqual(st_cl, 201)
        sid = created_cl["session"]["id"]
        ws = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws.recv_json(timeout=3.0)
            st_send, _, _ = self.request("POST", f"/api/sessions/{sid}/messages", body={"text": "Turn 1"})
            self.assertEqual(st_send, 202)
            self.drain_until(ws, lambda m, _: m.get("type") == "approval_request", timeout=6.0)

            st_bad_ans, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/approvals/req_perm_gate",
                body={"decision": "allow", "answers": {"Ready?": 123}},
            )
            self.assertEqual(st_bad_ans, 400)

            st_patch, _, _ = self.request(
                "PATCH",
                f"/api/sessions/{sid}",
                body={"permission_mode": "read_only"},
            )
            self.assertEqual(st_patch, 200)

            st_ok_ans, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/approvals/req_perm_gate",
                body={"decision": "allow", "answers": {"Ready?": "Yes", "ignored": None}},
            )
            self.assertEqual(st_ok_ans, 200)
            self.drain_until(ws, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)

            st_send2, _, _ = self.request("POST", f"/api/sessions/{sid}/messages", body={"text": "Turn 2"})
            self.assertEqual(st_send2, 202)
            self.drain_until(ws, lambda m, _: m.get("type") == "approval_request", timeout=6.0)
            self.request(
                "POST",
                f"/api/sessions/{sid}/approvals/req_perm_gate",
                body={"decision": "allow", "answers": {"Ready?": "Yes"}},
            )
            self.drain_until(ws, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)

            spawns = [json.loads(line) for line in spawn_log.read_text(encoding="utf-8").splitlines() if line]
            self.assertEqual(len(spawns), 2)
            self.assertIn("--dangerously-skip-permissions", spawns[0]["argv"])
            self.assertNotIn("--dangerously-skip-permissions", spawns[1]["argv"])
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_empty_reasoning_thinking_plan_and_text_items_are_not_persisted(self) -> None:
        _write_executable(
            self.fake_bin / "codex",
            """#!/usr/bin/python3
import json, sys

if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.180.0", flush=True)
    sys.exit(0)
if sys.argv[1:] == ["app-server", "--help"]:
    print("Usage: codex app-server", flush=True)
    sys.exit(0)

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method = msg.get("method")
    rpc_id = msg.get("id")
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rpc_id, "result": {"serverInfo": {"name": "codex"}}})
    elif method == "thread/start":
        emit({"jsonrpc": "2.0", "id": rpc_id, "result": {"thread": {"id": "thr_empty_1", "model": "gpt-5.4"}}})
    elif method == "turn/start":
        emit({"jsonrpc": "2.0", "id": rpc_id, "result": {"turn": {"id": "turn_empty_1"}}})
        emit({"jsonrpc": "2.0", "method": "turn/started", "params": {"threadId": "thr_empty_1", "turn": {"id": "turn_empty_1"}}})
        emit({"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": "thr_empty_1", "item": {"id": "rs_empty_1", "type": "reasoning", "summary": [], "content": []}}})
        emit({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_empty_1", "item": {"id": "rs_empty_1", "type": "reasoning", "summary": [], "content": []}}})
        emit({"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": "thr_empty_1", "item": {"id": "rs_ws_2", "type": "reasoning", "summary": []}}})
        emit({"jsonrpc": "2.0", "method": "item/reasoning/summaryTextDelta", "params": {"threadId": "thr_empty_1", "itemId": "rs_ws_2", "delta": "   \\n"}})
        emit({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_empty_1", "item": {"id": "rs_ws_2", "type": "reasoning", "summary": []}}})
        emit({"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": "thr_empty_1", "item": {"id": "rs_real_3", "type": "reasoning", "summary": []}}})
        emit({"jsonrpc": "2.0", "method": "item/reasoning/summaryTextDelta", "params": {"threadId": "thr_empty_1", "itemId": "rs_real_3", "delta": "Real thought"}})
        emit({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_empty_1", "item": {"id": "rs_real_3", "type": "reasoning", "summary": [{"text": "Real thought"}]}}})
        emit({"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": "thr_empty_1", "item": {"id": "pl_empty", "type": "plan"}}})
        emit({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_empty_1", "item": {"id": "pl_empty", "type": "plan", "text": ""}}})
        emit({"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": "thr_empty_1", "item": {"id": "am_empty", "type": "agentMessage"}}})
        emit({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_empty_1", "item": {"id": "am_empty", "type": "agentMessage", "text": "   "}}})
        emit({"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": "thr_empty_1", "item": {"id": "am_real", "type": "agentMessage"}}})
        emit({"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {"threadId": "thr_empty_1", "itemId": "am_real", "delta": "Final answer"}})
        emit({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_empty_1", "item": {"id": "am_real", "type": "agentMessage", "text": "Final answer"}}})
        emit({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": "thr_empty_1", "turn": {"id": "turn_empty_1", "status": "completed"}}})
""",
        )
        st, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "codex"},
        )
        self.assertEqual(st, 201)
        sid = created["session"]["id"]
        ws = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws.recv_json(timeout=3.0)
            self.request("POST", f"/api/sessions/{sid}/messages", body={"text": "Check empty reasoning"})
            self.drain_until(ws, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)
            _, _, state = self.request("GET", f"/api/sessions/{sid}/messages")
            msgs = state["messages"]
            thinkings = [m for m in msgs if m["kind"] == "thinking"]
            self.assertEqual([m["content"] for m in thinkings], ["Real thought"])
            plans = [m for m in msgs if m["kind"] == "plan"]
            self.assertEqual(plans, [])
            asst_texts = [m for m in msgs if m["role"] == "assistant" and m["kind"] == "text"]
            self.assertEqual([m["content"] for m in asst_texts], ["Final answer"])
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")

        _write_executable(
            self.fake_bin / "claude",
            """#!/usr/bin/python3
import json, sys

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    if msg.get("type") == "control_request":
        emit({"type": "control_response", "response": {"subtype": "success", "request_id": msg.get("request_id", ""), "response": {}}})
        continue
    if msg.get("type") == "user":
        emit({"type": "system", "subtype": "init", "session_id": "cl_empty_1", "model": "claude-sonnet-4-6"})
        emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}})
        emit({"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}})
        emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 1, "content_block": {"type": "thinking", "thinking": ""}}})
        emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 1, "delta": {"type": "thinking_delta", "thinking": "Kept thought"}}})
        emit({"type": "stream_event", "event": {"type": "content_block_stop", "index": 1}})
        emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 2, "content_block": {"type": "text", "text": ""}}})
        emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 2, "delta": {"type": "text_delta", "text": "Claude answer"}}})
        emit({"type": "stream_event", "event": {"type": "content_block_stop", "index": 2}})
        emit({
            "type": "assistant",
            "uuid": "u_empty_cl_1",
            "message": {
                "content": [
                    {"type": "thinking", "thinking": ""},
                    {"type": "thinking", "thinking": "Kept thought"},
                    {"type": "text", "text": "Claude answer"},
                ]
            },
        })
        emit({"type": "result", "session_id": "cl_empty_1", "is_error": False})
""",
        )
        st_cl, _, created_cl = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude"},
        )
        self.assertEqual(st_cl, 201)
        cl_sid = created_cl["session"]["id"]
        ws_cl = RawWSClient(self.host, self.port, f"/ws/chat/{cl_sid}?token={self.auth_token}")
        try:
            ws_cl.recv_json(timeout=3.0)
            self.request("POST", f"/api/sessions/{cl_sid}/messages", body={"text": "Check claude empty thinking"})
            self.drain_until(ws_cl, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)
            _, _, cl_state = self.request("GET", f"/api/sessions/{cl_sid}/messages")
            cl_msgs = cl_state["messages"]
            cl_thinkings = [m for m in cl_msgs if m["kind"] == "thinking"]
            self.assertEqual([m["content"] for m in cl_thinkings], ["Kept thought"])
            cl_texts = [m for m in cl_msgs if m["role"] == "assistant" and m["kind"] == "text"]
            self.assertEqual([m["content"] for m in cl_texts], ["Claude answer"])
        finally:
            ws_cl.close()
            self.request("DELETE", f"/api/sessions/{cl_sid}")

    def test_codex_v2_subagent_activity_wait_separation_and_child_isolation(self) -> None:
        _write_executable(
            self.fake_bin / "codex",
            """#!/usr/bin/python3
import json, sys

if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.190.0", flush=True)
    sys.exit(0)
if sys.argv[1:] == ["app-server", "--help"]:
    print("Usage: codex app-server", flush=True)
    sys.exit(0)

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method = msg.get("method")
    rpc_id = msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rpc_id, "result": {"serverInfo": {"name": "codex"}}})
    elif method == "thread/start":
        emit({"jsonrpc": "2.0", "id": rpc_id, "result": {"thread": {"id": "thr_main_v2", "model": "gpt-5.4"}}})
    elif method == "turn/start":
        inp = params.get("input") or []
        user_text = inp[0].get("text", "") if inp else ""
        if "START_SUBAGENTS" in user_text:
            emit({"jsonrpc": "2.0", "id": rpc_id, "result": {"turn": {"id": "turn_v2_1"}}})
            evts = [
                {"jsonrpc": "2.0", "method": "turn/started", "params": {"threadId": "thr_main_v2", "turn": {"id": "turn_v2_1"}}},
                {"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": "thr_main_v2", "item": {"id": "rs_v2_1", "type": "reasoning", "summary": []}}},
                {"jsonrpc": "2.0", "method": "item/reasoning/summaryTextDelta", "params": {"threadId": "thr_main_v2", "itemId": "rs_v2_1", "delta": "**Planning subagent work**\\nSpawning explorer..."}},
                {"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_main_v2", "item": {"id": "rs_v2_1", "type": "reasoning", "summary": [{"text": "**Planning subagent work**\\nSpawning explorer..."}]}}},
                {"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_main_v2", "item": {"id": "sa_start_1", "type": "subAgentActivity", "kind": "started", "agentThreadId": "thr_child_1", "agentPath": "/root/explorer", "model": "gpt-5.4", "reasoningEffort": "high"}}},
                {"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_main_v2", "item": {"id": "sa_root_1", "type": "subAgentActivity", "kind": "interacted", "agentThreadId": "thr_main_v2", "agentPath": "/root"}}},
                {"jsonrpc": "2.0", "method": "thread/started", "params": {"thread": {"id": "thr_child_2", "model": "gpt-5.4", "source": {"subAgent": {"thread_spawn": {"agent_path": "/root/tester", "agent_nickname": "Tester"}}}}}},
                {"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": "thr_child_1", "item": {"id": "child_cmd_1", "type": "commandExecution", "command": ["git", "status"], "exitCode": None}}},
                {"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_child_1", "item": {"id": "child_cmd_1", "type": "commandExecution", "command": ["git", "status"], "exitCode": 0, "aggregatedOutput": "clean"}}},
                {"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": "thr_child_1", "item": {"id": "child_stream_1", "type": "agentMessage"}}},
                {"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {"threadId": "thr_child_1", "itemId": "child_stream_1", "delta": "Working on audit..."}},
                {"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": "thr_main_v2", "item": {"id": "call_wait_1", "type": "collabAgentToolCall", "tool": "wait", "receiverThreadIds": ["thr_child_1"], "status": "inProgress"}}},
                {"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_main_v2", "item": {"id": "call_wait_1", "type": "collabAgentToolCall", "tool": "wait", "receiverThreadIds": ["thr_child_1"], "agentsStates": {}, "status": "completed"}}},
                {"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": "thr_main_v2", "turn": {"id": "turn_v2_1", "status": "completed"}}},
            ]
            for ev in evts:
                emit(ev)
        else:
            emit({"jsonrpc": "2.0", "id": rpc_id, "result": {"turn": {"id": "turn_v2_2"}}})
            evts = [
                {"jsonrpc": "2.0", "method": "turn/started", "params": {"threadId": "thr_main_v2", "turn": {"id": "turn_v2_2"}}},
                {"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_child_1", "item": {"id": "child_stream_1", "type": "agentMessage", "text": "Audit complete: 0 bugs."}}},
                {"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": "thr_child_1", "turn": {"id": "turn_c1", "status": "completed"}}},
                {"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_main_v2", "item": {"id": "subagent-completed-1", "type": "subAgentActivity", "kind": "completed", "agentThreadId": "thr_child_1", "agentPath": "/root/explorer"}}},
                {"jsonrpc": "2.0", "method": "thread/closed", "params": {"threadId": "thr_child_2"}},
                {"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": "thr_main_v2", "turn": {"id": "turn_v2_2", "status": "completed"}}},
            ]
            for ev in evts:
                emit(ev)
""",
        )

        st, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "codex"},
        )
        self.assertEqual(st, 201)
        sid = created["session"]["id"]
        ws = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            snap = ws.recv_json(timeout=3.0)
            self.assertEqual(snap.get("activity"), "")

            st1, _, _ = self.request("POST", f"/api/sessions/{sid}/messages", body={"text": "START_SUBAGENTS"})
            self.assertEqual(st1, 202)
            evs1 = self.drain_until(ws, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)
            activities = [e["activity"] for e in evs1 if e.get("type") == "activity"]
            self.assertIn("Thinking...", activities)
            self.assertIn("Planning subagent work", activities)
            self.assertIn("Coordinating with subagents", activities)
            self.assertIn("Waiting for subagents", activities)
            self.assertEqual(activities[-1], "")

            _, _, state1 = self.request("GET", f"/api/sessions/{sid}/messages")
            self.assertEqual(state1["activity"], "")
            msgs1 = state1["messages"]

            sub_cards = [m for m in msgs1 if m["kind"] == "tool_use" and m["metadata"].get("is_subagent") is True]
            self.assertEqual(len(sub_cards), 2)
            explorer_card = next(m for m in sub_cards if m["metadata"].get("tool_use_id") == "sa_start_1")
            self.assertEqual(explorer_card["status"], "running")
            self.assertEqual(explorer_card["metadata"]["subagent_role"], "explorer")
            self.assertEqual(explorer_card["metadata"]["subagent_path"], "/root/explorer")
            self.assertEqual(explorer_card["metadata"]["subagent_model"], "gpt-5.4")
            self.assertEqual(explorer_card["metadata"]["subagent_effort"], "high")
            self.assertEqual(explorer_card["metadata"]["subagent_activity"], "started")
            self.assertEqual(explorer_card["metadata"]["subagent_current_op"], "Run: git status")

            tester_card = next(m for m in sub_cards if m["metadata"].get("subagent_role") == "Tester")
            self.assertEqual(tester_card["status"], "running")

            self.assertFalse(any(m["metadata"].get("subagent_path") == "/root" for m in msgs1))

            wait_card = next(
                m for m in msgs1 if m["kind"] == "tool_use" and m["metadata"].get("tool_use_id") == "call_wait_1"
            )
            self.assertFalse(wait_card["metadata"].get("is_subagent"))
            self.assertEqual(wait_card["metadata"].get("output"), "Finished waiting")
            self.assertEqual(wait_card["content"], "Wait for subagents")

            child_stream_msg = next(
                m
                for m in msgs1
                if m["kind"] == "text" and m["metadata"].get("parent_tool_use_id") == "sa_start_1"
            )
            self.assertEqual(child_stream_msg["status"], "streaming")
            self.assertEqual(child_stream_msg["content"], "Working on audit...")

            st2, _, _ = self.request("POST", f"/api/sessions/{sid}/messages", body={"text": "FINISH_SUBAGENTS"})
            self.assertEqual(st2, 202)
            self.drain_until(ws, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)

            _, _, state2 = self.request("GET", f"/api/sessions/{sid}/messages")
            msgs2 = state2["messages"]
            explorer_done = next(m for m in msgs2 if m["metadata"].get("tool_use_id") == "sa_start_1")
            self.assertEqual(explorer_done["status"], "done")
            self.assertEqual(explorer_done["metadata"]["subagent_activity"], "completed")
            self.assertEqual(explorer_done["metadata"]["subagent_current_op"], "")
            self.assertEqual(explorer_done["metadata"]["subagent_last_message"], "Audit complete: 0 bugs.")

            child_done = next(
                m
                for m in msgs2
                if m["kind"] == "text" and m["metadata"].get("parent_tool_use_id") == "sa_start_1"
            )
            self.assertEqual(child_done["status"], "done")
            self.assertEqual(child_done["content"], "Audit complete: 0 bugs.")

            tester_done = next(m for m in msgs2 if m["metadata"].get("subagent_role") == "Tester")
            self.assertEqual(tester_done["status"], "done")
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_claude_primary_context_usage_background_subagent_and_activity(self) -> None:
        _write_executable(
            self.fake_bin / "claude",
            """#!/usr/bin/python3
import json, sys

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    if msg.get("type") == "control_request":
        emit({"type": "control_response", "response": {"subtype": "success", "request_id": msg.get("request_id", ""), "response": {}}})
        continue
    if msg.get("type") != "user":
        continue
    emit({"type": "system", "subtype": "init", "session_id": "cl_bg_sid_1", "model": "claude-sonnet-4-6"})
    emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}})
    emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "**Checking background tasks**\\nPreparing scan"}}})
    emit({"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}})
    emit({
        "type": "stream_event",
        "event": {
            "type": "content_block_start",
            "index": 1,
            "content_block": {
                "type": "tool_use",
                "id": "toolu_bg_1",
                "name": "Agent",
                "input": {
                    "subagent_type": "Explore",
                    "description": "Scan repo",
                    "run_in_background": True,
                },
            },
        },
    })
    emit({
        "type": "assistant",
        "uuid": "u_main_bg_1",
        "message": {
            "role": "assistant",
            "usage": {
                "input_tokens": 2000,
                "cache_creation_input_tokens": 500,
                "cache_read_input_tokens": 3000,
                "output_tokens": 400,
            },
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_bg_1",
                    "name": "Agent",
                    "input": {
                        "subagent_type": "Explore",
                        "description": "Scan repo",
                        "run_in_background": True,
                    },
                }
            ],
        },
    })
    emit({
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_bg_1", "content": "Launched background task task_bg_99", "is_error": False}
            ],
        },
    })
    emit({"type": "system", "subtype": "task_started", "task_id": "task_bg_99", "tool_use_id": "toolu_bg_1"})
    emit({"type": "system", "subtype": "task_progress", "task_id": "task_bg_99", "description": "Searching Python files"})
    emit({
        "type": "assistant",
        "parent_tool_use_id": "toolu_bg_1",
        "isSidechain": True,
        "message": {
            "role": "assistant",
            "usage": {"input_tokens": 80000, "output_tokens": 10000},
            "content": [{"type": "text", "text": "Scanning..."}],
        },
    })
    emit({"type": "tool_progress", "tool_name": "Grep"})
    emit({"type": "system", "subtype": "status", "status": "compacting"})
    emit({"type": "system", "subtype": "status", "status": ""})
    emit({
        "type": "system",
        "subtype": "task_notification",
        "task_id": "task_bg_99",
        "status": "completed",
        "summary": "Found 12 modules",
        "result": "Module list complete",
    })
    emit({
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "duration_ms": 600,
        "usage": {
            "input_tokens": 130000,
            "output_tokens": 15000,
        },
        "modelUsage": {
            "claude-sonnet-4-6": {
                "inputTokens": 80000,
                "outputTokens": 10000,
                "contextWindow": 200000,
            },
            "claude-haiku-4-5": {
                "inputTokens": 50000,
                "outputTokens": 5000,
                "contextWindow": 200000,
            },
        },
        "session_id": "cl_bg_sid_1",
    })
""",
        )

        st, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude"},
        )
        self.assertEqual(st, 201)
        sid = created["session"]["id"]
        ws = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            snap = ws.recv_json(timeout=3.0)
            self.assertEqual(snap.get("activity"), "")

            st_send, _, _ = self.request("POST", f"/api/sessions/{sid}/messages", body={"text": "Run bg scan"})
            self.assertEqual(st_send, 202)
            evs = self.drain_until(ws, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)

            activities = [e["activity"] for e in evs if e.get("type") == "activity"]
            self.assertIn("Thinking...", activities)
            self.assertIn("Checking background tasks", activities)
            self.assertIn("Running subagent", activities)
            self.assertIn("Running Grep...", activities)
            self.assertIn("Compacting context...", activities)
            self.assertEqual(activities[-1], "")

            bg_updates = [
                e["message"]
                for e in evs
                if e.get("type") == "message_updated"
                and e["message"]["metadata"].get("tool_use_id") == "toolu_bg_1"
            ]
            self.assertTrue(
                any(
                    u["status"] == "running"
                    and u["metadata"].get("subagent_launch_note") == "Launched background task task_bg_99"
                    for u in bg_updates
                )
            )
            self.assertTrue(
                any(
                    u["status"] == "running"
                    and u["metadata"].get("subagent_current_op") == "Searching Python files"
                    for u in bg_updates
                )
            )

            ctx_evs = [e for e in evs if e.get("type") == "context_usage"]
            self.assertEqual(len(ctx_evs), 1)
            self.assertEqual(ctx_evs[0]["context_usage"]["used_tokens"], 5900)
            self.assertEqual(ctx_evs[0]["context_usage"]["context_window"], 200000)
            self.assertEqual(ctx_evs[0]["context_usage"]["percent"], 2.9)

            _, _, state = self.request("GET", f"/api/sessions/{sid}/messages")
            self.assertEqual(state["activity"], "")
            self.assertEqual(state["context_usage"]["used_tokens"], 5900)
            bg_final = next(m for m in state["messages"] if m["metadata"].get("tool_use_id") == "toolu_bg_1")
            self.assertEqual(bg_final["status"], "done")
            self.assertEqual(bg_final["metadata"]["subagent_task_id"], "task_bg_99")
            self.assertEqual(bg_final["metadata"]["subagent_current_op"], "")
            self.assertEqual(bg_final["metadata"]["subagent_last_message"], "Found 12 modules")
            self.assertEqual(bg_final["metadata"]["output"], "Module list complete")
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_codex_file_change_diff_synthesis_list_command_actions_and_native_rollout_import(self) -> None:
        cwd = str(self.repo_dir)
        _, cmd_summary, cmd_meta = _summarize_codex_item_data(
            {
                "type": "commandExecution",
                "command": ["rg", "-n", "needle"],
                "exitCode": None,
                "commandActions": [{"type": "search"}, {"type": "read"}],
            },
            cwd=cwd,
        )
        self.assertEqual(cmd_summary, "Run: rg -n needle")
        self.assertNotIn("exit_code", cmd_meta)
        self.assertEqual(cmd_meta["command_actions"], ["search", "read"])

        fc_meta = _build_tool_metadata(
            "fileChange",
            {
                "changes": [
                    {"path": "created.py", "kind": "add", "diff": "a = 1\nb = 2\n"},
                    {"path": "removed.py", "kind": {"type": "delete"}, "diff": "old_line\n"},
                ]
            },
            cwd=cwd,
        )
        self.assertEqual(fc_meta["additions"], 2)
        self.assertEqual(fc_meta["deletions"], 1)
        self.assertIn("+a = 1", fc_meta["diff"])
        self.assertIn("-old_line", fc_meta["diff"])

        codex_dir = self.fake_home / ".codex" / "sessions" / "2026" / "12" / "02"
        codex_dir.mkdir(parents=True, exist_ok=True)
        rollout_path = codex_dir / "rollout-v5-import.jsonl"
        rollout_lines = [
            {
                "type": "session_meta",
                "timestamp": "2026-12-02T10:00:00Z",
                "payload": {"id": "cx_rollout_v5", "cwd": cwd},
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-02T10:00:00Z",
                "payload": {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "<environment_context><cwd>/repo</cwd></environment_context>"},
                        {"type": "input_text", "text": "<AGENTS.md>rules</AGENTS.md>"},
                    ],
                },
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-02T10:00:01Z",
                "payload": {"type": "task_started", "turn_id": "turn_rollout_1"},
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-02T10:00:01Z",
                "payload": {"type": "user_message", "message": "Fix rollout import"},
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-02T10:00:01Z",
                "payload": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Fix rollout import"}],
                },
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-02T10:00:02Z",
                "payload": {
                    "type": "item_completed",
                    "item": {"type": "Reasoning", "id": "rs_r1", "summary": [{"text": "Checking files"}]},
                },
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-02T10:00:03Z",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "CommandExecution",
                        "id": "cmd_r1",
                        "command": ["ls", "-la"],
                        "aggregated_output": "ok",
                        "exit_code": 0,
                        "command_actions": [{"type": "listFiles"}],
                    },
                },
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-02T10:00:04Z",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "FileChange",
                        "id": "fc_r1",
                        "changes": [{"path": "new.txt", "kind": {"type": "add"}, "diff": "alpha\nbeta\n"}],
                    },
                },
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-02T10:00:05Z",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "SubAgentActivity",
                        "id": "sa_r_start",
                        "kind": "started",
                        "agent_thread_id": "thr_sub_r1",
                        "agent_path": "/root/reviewer",
                        "model": "gpt-5.4",
                        "reasoning_effort": "high",
                    },
                },
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-02T10:00:06Z",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "SubAgentActivity",
                        "id": "sa_r_root",
                        "kind": "interacted",
                        "agent_path": "/root",
                    },
                },
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-02T10:00:07Z",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "SubAgentActivity",
                        "id": "sa_r_done",
                        "kind": "completed",
                        "agent_thread_id": "thr_sub_r1",
                        "agent_path": "/root/reviewer",
                    },
                },
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-02T10:00:08Z",
                "payload": {
                    "type": "item_completed",
                    "item": {"type": "AgentMessage", "id": "am_r1", "text": "All fixed."},
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-02T10:00:08Z",
                "payload": {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "All fixed."}],
                },
            },
        ]
        rollout_path.write_text("\n".join(json.dumps(line) for line in rollout_lines) + "\n", encoding="utf-8")

        st, _, imported = self.request(
            "POST",
            f"/api/worktrees/{self.wt_id}/native-sessions/import",
            body={"agent_type": "codex", "provider_session_id": "cx_rollout_v5"},
        )
        self.assertEqual(st, 201)
        sid = imported["session"]["id"]
        self.assertEqual(imported["session"]["title"], "Fix rollout import")
        try:
            _, _, state = self.request("GET", f"/api/sessions/{sid}/messages")
            msgs = state["messages"]

            user_msgs = [m for m in msgs if m["role"] == "user"]
            self.assertEqual(len(user_msgs), 1)
            self.assertEqual(user_msgs[0]["content"], "Fix rollout import")
            self.assertEqual(user_msgs[0]["metadata"].get("turn_id"), "turn_rollout_1")

            thinkings = [m for m in msgs if m["kind"] == "thinking"]
            self.assertEqual([m["content"] for m in thinkings], ["Checking files"])

            cmd_msg = next(
                m for m in msgs if m["kind"] == "tool_use" and m["metadata"].get("tool_name") == "commandExecution"
            )
            self.assertEqual(cmd_msg["metadata"]["command_actions"], ["listFiles"])
            self.assertEqual(cmd_msg["metadata"]["exit_code"], 0)
            self.assertEqual(cmd_msg["metadata"]["output"], "ok")

            fc_msg = next(
                m for m in msgs if m["kind"] == "tool_use" and m["metadata"].get("tool_name") == "fileChange"
            )
            self.assertEqual(fc_msg["metadata"]["additions"], 2)
            self.assertEqual(fc_msg["metadata"]["deletions"], 0)
            self.assertIn("+alpha", fc_msg["metadata"]["diff"])

            sub_msgs = [m for m in msgs if m["kind"] == "tool_use" and m["metadata"].get("is_subagent") is True]
            self.assertEqual(len(sub_msgs), 1)
            self.assertEqual(sub_msgs[0]["metadata"]["subagent_role"], "reviewer")
            self.assertEqual(sub_msgs[0]["metadata"]["subagent_activity"], "completed")
            self.assertEqual(sub_msgs[0]["status"], "done")

            asst_texts = [m for m in msgs if m["role"] == "assistant" and m["kind"] == "text"]
            self.assertEqual([m["content"] for m in asst_texts], ["All fixed."])
        finally:
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_parity_adversarial_fixes_subagent_races_context_window_and_markdown_add_diff(self) -> None:
        cwd = str(self.repo_dir)
        md_meta = _build_tool_metadata(
            "fileChange",
            {
                "changes": [
                    {
                        "path": "NOTES.md",
                        "kind": {"type": "add"},
                        "diff": "# Notes\n- first item\n- second item\n",
                    }
                ]
            },
            cwd=cwd,
        )
        self.assertEqual(md_meta["additions"], 3)
        self.assertEqual(md_meta["deletions"], 0)
        self.assertIn("+- first item", md_meta["diff"])

        codex_dir = self.fake_home / ".codex" / "sessions" / "2026" / "12" / "02"
        codex_dir.mkdir(parents=True, exist_ok=True)
        rollout_path = codex_dir / "rollout-v5-interacted.jsonl"
        rollout_lines = [
            {
                "type": "session_meta",
                "timestamp": "2026-12-02T11:00:00Z",
                "payload": {"id": "cx_rollout_interacted", "cwd": cwd},
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-02T11:00:00Z",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "# AGENTS.md instructions for /repo\nRules"}],
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-02T11:00:00Z",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "<skill>\n<name>verify</name>\n</skill>"}],
                },
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-02T11:00:01Z",
                "payload": {"type": "user_message", "message": "Follow up with researcher"},
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-02T11:00:02Z",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "SubAgentActivity",
                        "id": "call_interacted_1",
                        "kind": "interacted",
                        "agent_thread_id": "thr_reused_1",
                        "agent_path": "/root/orca_research",
                    },
                },
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-02T11:00:03Z",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "SubAgentActivity",
                        "id": "sa_done_reused_1",
                        "kind": "completed",
                        "agent_thread_id": "thr_reused_1",
                        "agent_path": "/root/orca_research",
                    },
                },
            },
        ]
        rollout_path.write_text("\n".join(json.dumps(x) for x in rollout_lines) + "\n", encoding="utf-8")
        st_imp, _, imported = self.request(
            "POST",
            f"/api/worktrees/{self.wt_id}/native-sessions/import",
            body={"agent_type": "codex", "provider_session_id": "cx_rollout_interacted"},
        )
        self.assertEqual(st_imp, 201)
        imp_sid = imported["session"]["id"]
        try:
            self.assertEqual(imported["session"]["title"], "Follow up with researcher")
            _, _, imp_state = self.request("GET", f"/api/sessions/{imp_sid}/messages")
            user_msgs = [m for m in imp_state["messages"] if m["role"] == "user"]
            self.assertEqual([m["content"] for m in user_msgs], ["Follow up with researcher"])
            sub_cards = [
                m for m in imp_state["messages"] if m["kind"] == "tool_use" and m["metadata"].get("is_subagent") is True
            ]
            self.assertEqual(len(sub_cards), 1)
            self.assertEqual(sub_cards[0]["metadata"]["subagent_role"], "orca_research")
            self.assertEqual(sub_cards[0]["status"], "done")
        finally:
            self.request("DELETE", f"/api/sessions/{imp_sid}")

        _write_executable(
            self.fake_bin / "codex",
            """#!/usr/bin/python3
import json, sys

if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.180.0", flush=True)
    sys.exit(0)
if sys.argv[1:] == ["app-server", "--help"]:
    print("Usage: codex app-server", flush=True)
    sys.exit(0)

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method = msg.get("method")
    rpc_id = msg.get("id")
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rpc_id, "result": {"serverInfo": {"name": "codex"}}})
    elif method == "thread/start":
        emit({"jsonrpc": "2.0", "id": rpc_id, "result": {"thread": {"id": "thr_race_main", "model": "gpt-6-luna"}}})
    elif method == "turn/start":
        emit({"jsonrpc": "2.0", "id": rpc_id, "result": {"turn": {"id": "turn_race_1"}}})
        emit({"jsonrpc": "2.0", "method": "turn/started", "params": {"threadId": "thr_race_main", "turn": {"id": "turn_race_1"}}})
        emit({"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": "thr_race_main", "item": {"id": "call_sp_empty", "type": "collabAgentToolCall", "tool": "spawnAgent", "prompt": "Audit auth", "receiverThreadIds": []}}})
        emit({"jsonrpc": "2.0", "method": "thread/started", "params": {"thread": {"id": "thr_race_child", "agentNickname": "auth_audit", "source": {"subAgent": {"thread_spawn": {"parent_thread_id": "thr_race_main", "agent_path": "/root/auth_audit"}}}}}})
        emit({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_race_main", "item": {"id": "call_sp_empty", "type": "collabAgentToolCall", "tool": "spawnAgent", "prompt": "Audit auth", "status": "completed", "receiverThreadIds": ["thr_race_child"], "agentsStates": {"thr_race_child": {"status": "running"}}}}})
        emit({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_race_main", "item": {"id": "sa_done_race", "type": "subAgentActivity", "kind": "completed", "agentThreadId": "thr_race_child", "agentPath": "/root/auth_audit"}}})
        emit({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_race_main", "item": {"id": "sa_late_start", "type": "subAgentActivity", "kind": "started", "agentThreadId": "thr_race_child", "agentPath": "/root/auth_audit"}}})
        emit({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_race_main", "item": {"id": "sa_int_1", "type": "subAgentActivity", "kind": "interacted", "agentThreadId": "thr_race_reused", "agentPath": "/root/reused_worker"}}})
        emit({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_race_reused", "item": {"id": "c_reused_cmd", "type": "commandExecution", "command": "ls", "exitCode": 0, "status": "completed"}}})
        emit({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": "thr_race_main", "turn": {"id": "turn_race_1", "status": "interrupted"}}})
""",
        )
        st_cx, _, created_cx = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "codex"},
        )
        self.assertEqual(st_cx, 201)
        cx_sid = created_cx["session"]["id"]
        ws_cx = RawWSClient(self.host, self.port, f"/ws/chat/{cx_sid}?token={self.auth_token}")
        try:
            ws_cx.recv_json(timeout=3.0)
            self.request("POST", f"/api/sessions/{cx_sid}/messages", body={"text": "Test subagent races"})
            self.drain_until(ws_cx, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)
            _, _, cx_state = self.request("GET", f"/api/sessions/{cx_sid}/messages")
            subs = [
                m for m in cx_state["messages"] if m["kind"] == "tool_use" and m["metadata"].get("is_subagent") is True
            ]
            self.assertEqual(len(subs), 2)
            self.assertTrue(all(m["status"] == "done" for m in subs))
            reused = next(m for m in subs if m["metadata"].get("subagent_role") == "reused_worker")
            reused_children = [
                m for m in cx_state["messages"] if m["metadata"].get("parent_tool_use_id") == reused["metadata"]["tool_use_id"]
            ]
            self.assertEqual(len(reused_children), 1)
        finally:
            ws_cx.close()
            self.request("DELETE", f"/api/sessions/{cx_sid}")

        _write_executable(
            self.fake_bin / "claude",
            """#!/usr/bin/python3
import json, sys

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    if msg.get("type") == "control_request":
        emit({"type": "control_response", "response": {"subtype": "success", "request_id": msg.get("request_id", ""), "response": {}}})
        continue
    if msg.get("type") == "user":
        emit({"type": "system", "subtype": "init", "session_id": "cl_race_1", "model": "claude-sonnet-4-6[1m]"})
        emit({
            "type": "assistant",
            "uuid": "u_cl_race_1",
            "message": {
                "model": "claude-sonnet-4-6",
                "usage": {"input_tokens": 100000, "output_tokens": 0},
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_bg_race",
                        "name": "Agent",
                        "input": {"description": "Bg job", "run_in_background": True},
                    }
                ],
            },
        })
        emit({"type": "system", "subtype": "task_started", "task_id": "task_race_1", "tool_use_id": "toolu_bg_race"})
        emit({"type": "system", "subtype": "task_notification", "task_id": "task_race_1", "status": "failed", "result": "Real boom"})
        emit({
            "type": "user",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "toolu_bg_race", "content": "Async agent launched"}],
            },
        })
        emit({"type": "system", "subtype": "task_progress", "task_id": "task_race_1", "description": "Late progress"})
        emit({
            "type": "result",
            "session_id": "cl_race_1",
            "is_error": False,
            "modelUsage": {
                "claude-haiku-4-5-20251001": {"contextWindow": 200000, "inputTokens": 50000},
                "claude-sonnet-4-6": {"contextWindow": 1000000, "inputTokens": 100000},
            },
        })
""",
        )
        st_cl, _, created_cl = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude", "model": "sonnet"},
        )
        self.assertEqual(st_cl, 201)
        cl_sid = created_cl["session"]["id"]
        ws_cl = RawWSClient(self.host, self.port, f"/ws/chat/{cl_sid}?token={self.auth_token}")
        try:
            ws_cl.recv_json(timeout=3.0)
            self.request("POST", f"/api/sessions/{cl_sid}/messages", body={"text": "Test claude races"})
            self.drain_until(ws_cl, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)
            _, _, cl_state = self.request("GET", f"/api/sessions/{cl_sid}/messages")
            self.assertEqual(cl_state["context_usage"]["context_window"], 1000000)
            self.assertEqual(cl_state["context_usage"]["percent"], 10.0)
            bg_card = next(m for m in cl_state["messages"] if m["metadata"].get("tool_use_id") == "toolu_bg_race")
            self.assertEqual(bg_card["status"], "error")
            self.assertTrue(bg_card["metadata"]["is_error"])
            self.assertEqual(bg_card["metadata"]["output"], "Real boom")
            self.assertEqual(bg_card["metadata"]["subagent_launch_note"], "Async agent launched")
        finally:
            ws_cl.close()
            self.request("DELETE", f"/api/sessions/{cl_sid}")

    def test_claude_native_discovery_and_import_skip_subagents_and_sidechain(self) -> None:
        proj_dir = self.fake_home / ".claude" / "projects" / "orca-subagent-proj"
        sub_dir = proj_dir / "sess-main-1" / "subagents"
        sub_dir.mkdir(parents=True, exist_ok=True)
        cwd_str = str(self.repo_dir.resolve())

        main_file = proj_dir / "sess-main-1.jsonl"
        main_file.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "user",
                            "sessionId": "sess-main-1",
                            "cwd": cwd_str,
                            "timestamp": "2026-11-01T10:00:00Z",
                            "message": {"role": "user", "content": "Main root prompt"},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "assistant",
                            "sessionId": "sess-main-1",
                            "cwd": cwd_str,
                            "timestamp": "2026-11-01T10:00:05Z",
                            "message": {"role": "assistant", "content": [{"type": "text", "text": "Main reply"}]},
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        sub_file = sub_dir / "agent-xyz.jsonl"
        sub_file.write_text(
            json.dumps(
                {
                    "type": "user",
                    "sessionId": "sess-main-1",
                    "cwd": cwd_str,
                    "isSidechain": True,
                    "timestamp": "2026-11-01T10:05:00Z",
                    "message": {"role": "user", "content": "Subagent internal prompt"},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        sidechain_top = proj_dir / "sidechain-orphan.jsonl"
        sidechain_top.write_text(
            json.dumps(
                {
                    "type": "user",
                    "sessionId": "sess-sidechain-only",
                    "cwd": cwd_str,
                    "isSidechain": True,
                    "timestamp": "2026-11-01T10:06:00Z",
                    "message": {"role": "user", "content": "Orphan sidechain"},
                }
            )
            + "\n",
            encoding="utf-8",
        )

        old_ts = time.time() - 120
        new_ts = time.time()
        os.utime(main_file, (old_ts, old_ts))
        os.utime(sub_file, (new_ts, new_ts))
        os.utime(sidechain_top, (new_ts, new_ts))

        discovered = discover_native_sessions(cwd_str)
        claude_found = [s for s in discovered if s["agent_type"] == "claude"]
        self.assertEqual([s["provider_session_id"] for s in claude_found], ["sess-main-1"])
        self.assertEqual(claude_found[0]["title"], "Main root prompt")

        title, msgs = load_native_transcript("claude", "sess-main-1", cwd_str)
        self.assertEqual(title, "Main root prompt")
        self.assertEqual([m["content"] for m in msgs], ["Main root prompt", "Main reply"])

    def test_send_ordering_colon_parent_item_finalization_and_output_guard(self) -> None:
        _write_executable(
            self.fake_bin / "codex",
            """#!/usr/bin/python3
import json, sys

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.175.0", flush=True)
    sys.exit(0)
if args == ["app-server", "--help"]:
    print("Usage: codex app-server", flush=True)
    sys.exit(0)
if args != ["app-server"]:
    sys.exit(1)

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method = msg.get("method")
    rpc_id = msg.get("id")
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rpc_id, "result": {"serverInfo": {"name": "codex"}}})
    elif method == "initialized":
        continue
    elif method == "thread/start":
        emit({"jsonrpc": "2.0", "id": rpc_id, "result": {"thread": {"id": "thr_order_1", "model": "gpt-5.4"}}})
    elif method == "turn/start":
        emit({"jsonrpc": "2.0", "method": "turn/started", "params": {"threadId": "thr_order_1", "turn": {"id": "turn_ord_1"}}})
        emit({"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": "thr_order_1", "item": {"id": "ns:parent_stream_1", "type": "agentMessage"}}})
        emit({"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {"threadId": "thr_order_1", "itemId": "ns:parent_stream_1", "delta": "Fast assistant reply"}})
        emit({"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": "thr_order_1", "item": {"id": "cmd_keep_out", "type": "commandExecution", "command": "echo hi"}}})
        emit({"jsonrpc": "2.0", "method": "item/commandExecution/outputDelta", "params": {"threadId": "thr_order_1", "itemId": "cmd_keep_out", "delta": "streamed line"}})
        emit({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_order_1", "item": {"id": "cmd_keep_out", "type": "commandExecution", "command": "echo hi", "aggregatedOutput": "", "exitCode": 0}}})
        emit({"jsonrpc": "2.0", "method": "item/started", "params": {"threadId": "thr_order_1", "item": {"id": "cmd_clear_trunc", "type": "commandExecution", "command": "seq 10"}}})
        emit({"jsonrpc": "2.0", "method": "item/commandExecution/outputDelta", "params": {"threadId": "thr_order_1", "itemId": "cmd_clear_trunc", "delta": "x" * 150000}})
        emit({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "thr_order_1", "item": {"id": "cmd_clear_trunc", "type": "commandExecution", "command": "seq 10", "aggregatedOutput": "short final", "exitCode": 0}}})
        emit({"jsonrpc": "2.0", "id": rpc_id, "result": {"turn": {"id": "turn_ord_1"}}})
        emit({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": "thr_order_1", "turn": {"id": "turn_ord_1", "status": "completed"}}})
""",
        )
        st, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "codex"},
        )
        self.assertEqual(st, 201)
        sid = created["session"]["id"]
        ws = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws.recv_json(timeout=3.0)
            st_send, _, _ = self.request("POST", f"/api/sessions/{sid}/messages", body={"text": "First user msg"})
            self.assertEqual(st_send, 202)
            evs = self.drain_until(ws, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)
            added = [e["message"] for e in evs if e.get("type") == "message_added"]
            first_user_idx = next(i for i, m in enumerate(added) if m["role"] == "user")
            first_asst_idx = next(i for i, m in enumerate(added) if m["role"] == "assistant")
            self.assertLess(first_user_idx, first_asst_idx)

            _, _, state = self.request("GET", f"/api/sessions/{sid}/messages")
            asst_text = next(m for m in state["messages"] if m["role"] == "assistant" and m["kind"] == "text")
            self.assertEqual(asst_text["status"], "done")
            self.assertEqual(asst_text["content"], "Fast assistant reply")

            tools = [m for m in state["messages"] if m["kind"] == "tool_use"]
            keep_tool = next(m for m in tools if "echo hi" in m["content"])
            self.assertEqual(keep_tool["metadata"]["output"], "streamed line")
            clear_tool = next(m for m in tools if "seq 10" in m["content"])
            self.assertEqual(clear_tool["metadata"]["output"], "short final")
            self.assertNotIn("output_truncated", clear_tool["metadata"])
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_codex_exec_truncation_finalization_and_clean_interrupt(self) -> None:
        _write_executable(
            self.fake_bin / "codex",
            """#!/usr/bin/python3
import json, sys, time

args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.175.0", flush=True)
    sys.exit(0)
if args == ["app-server", "--help"] or args == ["app-server"]:
    sys.exit(1)

prompt = sys.stdin.read().strip()
def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

emit({"type": "thread.started", "thread_id": "thr_exec_hard"})
if "HANG_INTERRUPT" in prompt:
    emit({"type": "item.started", "item": {"id": "it_hang", "type": "agent_message", "text": "Working..."}})
    time.sleep(30)
else:
    emit({"type": "item.started", "item": {"id": "it_big", "type": "command_execution", "command": "cat huge", "aggregated_output": "Z" * 160000}})
    emit({"type": "item.started", "item": {"id": "it_open", "type": "agent_message", "text": "Partial stream"}})
    emit({"type": "turn.completed", "usage": {}})
""",
        )
        st, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "codex"},
        )
        self.assertEqual(st, 201)
        sid = created["session"]["id"]
        ws = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws.recv_json(timeout=3.0)
            st_send, _, _ = self.request("POST", f"/api/sessions/{sid}/messages", body={"text": "Run huge"})
            self.assertEqual(st_send, 202)
            self.drain_until(ws, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)
            _, _, state1 = self.request("GET", f"/api/sessions/{sid}/messages")
            tool_msg = next(m for m in state1["messages"] if m["kind"] == "tool_use")
            self.assertTrue(tool_msg["metadata"].get("output_truncated"))
            self.assertLessEqual(len(tool_msg["metadata"]["output"].encode("utf-8")), 131072)
            self.assertEqual(tool_msg["status"], "done")
            open_msg = next(m for m in state1["messages"] if m["role"] == "assistant" and m["kind"] == "text")
            self.assertEqual(open_msg["status"], "done")

            st_send2, _, _ = self.request("POST", f"/api/sessions/{sid}/messages", body={"text": "HANG_INTERRUPT"})
            self.assertEqual(st_send2, 202)
            self.drain_until(
                ws,
                lambda m, _: m.get("type") == "message_added" and m["message"].get("content") == "Working...",
                timeout=5.0,
            )
            st_intr, _, _ = self.request("POST", f"/api/sessions/{sid}/interrupt", body={})
            self.assertEqual(st_intr, 200)
            self.drain_until(ws, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)
            _, _, state2 = self.request("GET", f"/api/sessions/{sid}/messages")
            self.assertFalse(any(m["kind"] == "error" for m in state2["messages"]))
            hang_msg = next(m for m in state2["messages"] if m["content"] == "Working...")
            self.assertEqual(hang_msg["status"], "done")
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_default_full_permission_orca_ctl_toggle_and_fork_isolation(self) -> None:
        claude_log = self.tmp_dir / "ctl_claude.jsonl"
        _write_executable(
            self.fake_bin / "claude",
            f"""#!/usr/bin/python3
import json, os, sys

LOG = {str(claude_log)!r}
args = sys.argv[1:]
if args == ["--version"]:
    print("2.1.302 (Claude Code)", flush=True)
    sys.exit(0)
if "--include-partial-messages" not in args:
    sys.exit(0)

def record(entry):
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")

record({{
    "kind": "spawn",
    "argv": args,
    "ORCA_WEB_URL": os.environ.get("ORCA_WEB_URL"),
    "ORCA_WEB_SESSION_ID": os.environ.get("ORCA_WEB_SESSION_ID"),
    "ORCA_WEB_WORKTREE_ID": os.environ.get("ORCA_WEB_WORKTREE_ID"),
    "ORCA_WEB_TOKEN": os.environ.get("ORCA_WEB_TOKEN"),
    "PATH": os.environ.get("PATH", ""),
}})

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

sid = "cl_ctl_sess_1"
if "--fork-session" in args:
    sid = "cl_ctl_fork_1"
elif "--resume" in args:
    idx = args.index("--resume")
    if idx + 1 < len(args):
        sid = args[idx + 1]

emit({{"type": "system", "subtype": "init", "session_id": sid, "model": "claude-sonnet-4-6"}})
turn = 0
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    if msg.get("type") == "user":
        turn += 1
        emit({{"type": "assistant", "uuid": f"u_{{sid}}_{{turn}}", "message": {{"content": [{{"type": "text", "text": f"ok {{turn}}"}}]}}}})
        emit({{"type": "result", "session_id": sid, "is_error": False}})
""",
        )

        codex_log = self.tmp_dir / "ctl_codex.jsonl"
        _write_executable(
            self.fake_bin / "codex",
            f"""#!/usr/bin/python3
import json, os, sys

LOG = {str(codex_log)!r}
args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.180.0", flush=True)
    sys.exit(0)
if args == ["app-server", "--help"]:
    print("Usage: codex app-server", flush=True)
    sys.exit(0)

def record(entry):
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

tid = "thr_ctl_1"
spawn_logged = False
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method = msg.get("method")
    rpc_id = msg.get("id")
    if method == "model/list":
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"data": []}}}})
    elif method in ("thread/start", "thread/resume"):
        if not spawn_logged:
            spawn_logged = True
            record({{
                "kind": "spawn",
                "ORCA_WEB_URL": os.environ.get("ORCA_WEB_URL"),
                "ORCA_WEB_SESSION_ID": os.environ.get("ORCA_WEB_SESSION_ID"),
                "ORCA_WEB_WORKTREE_ID": os.environ.get("ORCA_WEB_WORKTREE_ID"),
                "ORCA_WEB_TOKEN": os.environ.get("ORCA_WEB_TOKEN"),
                "PATH": os.environ.get("PATH", ""),
            }})
        record({{"kind": method, "params": msg.get("params") or {{}}}})
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"thread": {{"id": tid, "model": "gpt-5.4"}}}}}})
    elif method == "initialize":
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"serverInfo": {{"name": "codex"}}}}}})
    elif method == "turn/start":
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"turn": {{"id": "turn_ctl_1"}}}}}})
        emit({{"jsonrpc": "2.0", "method": "turn/started", "params": {{"threadId": tid, "turn": {{"id": "turn_ctl_1"}}}}}})
        emit({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"threadId": tid, "item": {{"id": "am_1", "type": "agentMessage", "text": "done"}}}}}})
        emit({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"threadId": tid, "turn": {{"id": "turn_ctl_1", "status": "completed"}}}}}})
""",
        )

        os.environ["ORCA_WEB_URL"] = "http://leaked.invalid:1"
        os.environ["ORCA_WEB_TOKEN"] = "leaked-token"

        st_h1, _, health1 = self.request("GET", "/api/health")
        self.assertEqual(st_h1, 200)
        self.assertEqual(health1["settings"], {"orca_ctl_enabled": True})

        bad_st1, _, _ = self.request("PATCH", "/api/settings", body={"orca_ctl_enabled": "yes"})
        self.assertEqual(bad_st1, 400)
        bad_st2, _, _ = self.request("PATCH", "/api/settings", body={"orca_ctl_enabled": 1})
        self.assertEqual(bad_st2, 400)
        bad_st3, _, _ = self.request("PATCH", "/api/settings", body={"unknown_key": True})
        self.assertEqual(bad_st3, 400)

        st_cl, _, cl_created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude"},
        )
        self.assertEqual(st_cl, 201)
        cl_sess = cl_created["session"]
        cl_sid = cl_sess["id"]
        self.assertEqual(cl_sess["permission_mode"], "full")
        self.assertNotIn("orca_ctl_enabled", cl_sess)
        self.assertEqual(cl_sess["parent_session_id"], "")

        bin_dir = str((Path(__file__).resolve().parent.parent / "bin").resolve())
        expected_url = f"http://{self.host}:{self.port}"
        ws_events = RawWSClient(self.host, self.port, f"/ws/events?token={self.auth_token}")
        ws_cl = RawWSClient(self.host, self.port, f"/ws/chat/{cl_sid}?token={self.auth_token}")
        cl_off_sid = ""
        fork_sid = ""
        try:
            ws_cl.recv_json(timeout=3.0)
            st_m1, _, _ = self.request("POST", f"/api/sessions/{cl_sid}/messages", body={"text": "Turn 1"})
            self.assertEqual(st_m1, 202)
            self.drain_until(ws_cl, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)

            st_off, _, off_body = self.request(
                "PATCH", "/api/settings", body={"orca_ctl_enabled": False}
            )
            self.assertEqual(st_off, 200)
            self.assertEqual(off_body["settings"], {"orca_ctl_enabled": False})
            off_evs = self.drain_until(
                ws_events,
                lambda m, _: m.get("type") == "settings_updated"
                and m.get("settings") == {"orca_ctl_enabled": False},
                timeout=3.0,
            )
            self.assertTrue(
                any(ev.get("type") == "settings_updated" for ev in off_evs),
                "PATCH /api/settings must broadcast settings_updated",
            )
            _, _, health_off = self.request("GET", "/api/health")
            self.assertEqual(health_off["settings"], {"orca_ctl_enabled": False})
            self.assertEqual(self.app.build_agent_control_env(cl_sid, self.wt_id), {})

            st_m2, _, _ = self.request("POST", f"/api/sessions/{cl_sid}/messages", body={"text": "Turn 2"})
            self.assertEqual(st_m2, 202)
            self.drain_until(ws_cl, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)

            st_cl_off, _, cl_off_created = self.request(
                "POST",
                "/api/sessions",
                body={"worktree_id": self.wt_id, "agent_type": "claude"},
            )
            self.assertEqual(st_cl_off, 201)
            cl_off_sid = cl_off_created["session"]["id"]
            ws_cl_off = RawWSClient(self.host, self.port, f"/ws/chat/{cl_off_sid}?token={self.auth_token}")
            try:
                ws_cl_off.recv_json(timeout=3.0)
                st_m3, _, _ = self.request(
                    "POST", f"/api/sessions/{cl_off_sid}/messages", body={"text": "Turn while off"}
                )
                self.assertEqual(st_m3, 202)
                self.drain_until(
                    ws_cl_off, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0
                )
            finally:
                ws_cl_off.close()

            st_fork, _, fork_body = self.request("POST", f"/api/sessions/{cl_sid}/fork", body={})
            self.assertEqual(st_fork, 201)
            fork_sess = fork_body["session"]
            fork_sid = fork_sess["id"]
            self.assertNotIn("orca_ctl_enabled", fork_sess)
            self.assertEqual(fork_sess["parent_session_id"], "")

            st_on, _, on_body = self.request(
                "PATCH", "/api/settings", body={"orca_ctl_enabled": True}
            )
            self.assertEqual(st_on, 200)
            self.assertEqual(on_body["settings"], {"orca_ctl_enabled": True})

            ws_fork = RawWSClient(self.host, self.port, f"/ws/chat/{fork_sid}?token={self.auth_token}")
            try:
                ws_fork.recv_json(timeout=3.0)
                st_fm, _, _ = self.request("POST", f"/api/sessions/{fork_sid}/messages", body={"text": "Fork turn"})
                self.assertEqual(st_fm, 202)
                self.drain_until(ws_fork, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)
            finally:
                ws_fork.close()

            cl_spawns = [
                json.loads(line)
                for line in claude_log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(cl_spawns), 3)
            self.assertIn("--dangerously-skip-permissions", cl_spawns[0]["argv"])
            self.assertIn("--append-system-prompt", cl_spawns[0]["argv"])
            hint_idx = cl_spawns[0]["argv"].index("--append-system-prompt")
            self.assertEqual(cl_spawns[0]["argv"][hint_idx + 1], build_orca_ctl_pointer())
            self.assertEqual(cl_spawns[0]["ORCA_WEB_URL"], expected_url)
            self.assertEqual(cl_spawns[0]["ORCA_WEB_SESSION_ID"], cl_sid)
            self.assertEqual(cl_spawns[0]["ORCA_WEB_WORKTREE_ID"], self.wt_id)
            self.assertEqual(cl_spawns[0]["ORCA_WEB_TOKEN"], self.auth_token)
            self.assertIn(bin_dir, cl_spawns[0]["PATH"].split(os.pathsep))

            self.assertNotIn("--append-system-prompt", cl_spawns[1]["argv"])
            self.assertIsNone(cl_spawns[1]["ORCA_WEB_URL"])
            self.assertIsNone(cl_spawns[1]["ORCA_WEB_SESSION_ID"])
            self.assertIsNone(cl_spawns[1]["ORCA_WEB_WORKTREE_ID"])
            self.assertIsNone(cl_spawns[1]["ORCA_WEB_TOKEN"])

            self.assertIn("--append-system-prompt", cl_spawns[2]["argv"])
            self.assertEqual(cl_spawns[2]["ORCA_WEB_URL"], expected_url)
            self.assertEqual(cl_spawns[2]["ORCA_WEB_SESSION_ID"], fork_sid)
        finally:
            ws_events.close()
            ws_cl.close()
            self.request("PATCH", "/api/settings", body={"orca_ctl_enabled": True})
            self.request("DELETE", f"/api/sessions/{cl_sid}")
            if cl_off_sid:
                self.request("DELETE", f"/api/sessions/{cl_off_sid}")
            if fork_sid:
                self.request("DELETE", f"/api/sessions/{fork_sid}")

        st_cx, _, cx_created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "codex"},
        )
        self.assertEqual(st_cx, 201)
        cx_sess = cx_created["session"]
        cx_sid = cx_sess["id"]
        self.assertEqual(cx_sess["permission_mode"], "full")
        self.assertNotIn("orca_ctl_enabled", cx_sess)

        ws_cx = RawWSClient(self.host, self.port, f"/ws/chat/{cx_sid}?token={self.auth_token}")
        try:
            ws_cx.recv_json(timeout=3.0)
            st_c1, _, _ = self.request("POST", f"/api/sessions/{cx_sid}/messages", body={"text": "Codex 1"})
            self.assertEqual(st_c1, 202)
            self.drain_until(ws_cx, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)

            st_cx_off, _, _ = self.request(
                "PATCH", "/api/settings", body={"orca_ctl_enabled": False}
            )
            self.assertEqual(st_cx_off, 200)
            st_cx_perm, _, _ = self.request(
                "PATCH", f"/api/sessions/{cx_sid}", body={"permission_mode": "read_only"}
            )
            self.assertEqual(st_cx_perm, 200)

            st_c2, _, _ = self.request("POST", f"/api/sessions/{cx_sid}/messages", body={"text": "Codex 2"})
            self.assertEqual(st_c2, 202)
            self.drain_until(ws_cx, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)

            cx_entries = [
                json.loads(line)
                for line in codex_log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            cx_spawns = [e for e in cx_entries if e["kind"] == "spawn"]
            cx_starts = [e for e in cx_entries if e["kind"] == "thread/start"]
            cx_resumes = [e for e in cx_entries if e["kind"] == "thread/resume"]
            self.assertEqual(len(cx_spawns), 2)
            self.assertEqual(len(cx_starts), 1)
            self.assertEqual(len(cx_resumes), 1)

            start_params = cx_starts[0]["params"]
            self.assertEqual(start_params["approvalPolicy"], "never")
            self.assertEqual(start_params["sandbox"], "danger-full-access")
            self.assertEqual(start_params["developerInstructions"], build_orca_ctl_pointer())
            start_cfg = start_params["config"]
            self.assertEqual(start_cfg["shell_environment_policy.set.ORCA_WEB_URL"], expected_url)
            self.assertEqual(start_cfg["shell_environment_policy.set.ORCA_WEB_SESSION_ID"], cx_sid)
            self.assertEqual(start_cfg["shell_environment_policy.set.ORCA_WEB_WORKTREE_ID"], self.wt_id)
            self.assertEqual(start_cfg["shell_environment_policy.set.ORCA_WEB_TOKEN"], self.auth_token)
            self.assertIn(bin_dir, start_cfg["shell_environment_policy.set.PATH"].split(os.pathsep))

            resume_params = cx_resumes[0]["params"]
            self.assertNotIn("developerInstructions", resume_params)
            self.assertNotIn("config", resume_params)
            self.assertIsNone(cx_spawns[1]["ORCA_WEB_URL"])
            self.assertIsNone(cx_spawns[1]["ORCA_WEB_TOKEN"])
        finally:
            ws_cx.close()
            self.request("PATCH", "/api/settings", body={"orca_ctl_enabled": True})
            self.request("DELETE", f"/api/sessions/{cx_sid}")

    def test_orca_ctl_cli_dispatch_cross_repo_proxy_bypass_depth_and_worktree(self) -> None:
        codex_log = self.tmp_dir / "dispatch_codex.jsonl"
        _write_executable(
            self.fake_bin / "codex",
            f"""#!/usr/bin/python3
import json, os, sys

LOG = {str(codex_log)!r}
args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.180.0", flush=True)
    sys.exit(0)
if args == ["app-server", "--help"]:
    print("Usage: codex app-server", flush=True)
    sys.exit(0)

def record(entry):
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

tid = f"thr_disp_{{os.getpid()}}"
turn_n = 0
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method = msg.get("method")
    rpc_id = msg.get("id")
    if method == "initialize":
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"serverInfo": {{"name": "codex"}}}}}})
    elif method in ("thread/start", "thread/resume"):
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"thread": {{"id": tid, "model": "gpt-5.4"}}}}}})
    elif method == "turn/start":
        turn_n += 1
        params = msg.get("params") or {{}}
        prompt_text = ""
        for item in params.get("input") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                prompt_text += str(item.get("text") or "")
        record({{"session_id": os.environ.get("ORCA_WEB_SESSION_ID"), "prompt": prompt_text}})
        turn_id = f"turn_{{turn_n}}"
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"turn": {{"id": turn_id}}}}}})
        emit({{"jsonrpc": "2.0", "method": "turn/started", "params": {{"threadId": tid, "turn": {{"id": turn_id}}}}}})
        emit({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"threadId": tid, "item": {{"id": f"am_{{turn_n}}", "type": "agentMessage", "text": f"Ack: {{prompt_text}}"}}}}}})
        emit({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"threadId": tid, "turn": {{"id": turn_id, "status": "completed"}}}}}})
""",
        )

        repo2_dir = self.tmp_dir / "service-api"
        _init_git_repo(repo2_dir)
        st_r2, _, reg2 = self.request("POST", "/api/repos", body={"path": str(repo2_dir)})
        self.assertEqual(st_r2, 201)
        repo2_id = reg2["repo"]["id"]

        st_parent, _, parent_created = self.request(
            "POST",
            "/api/sessions",
            body={
                "worktree_id": self.wt_id,
                "agent_type": "codex",
                "permission_mode": "read_only",
                "title": "Coordinator",
            },
        )
        self.assertEqual(st_parent, 201)
        parent_sid = parent_created["session"]["id"]

        ctl_bin = str((Path(__file__).resolve().parent.parent / "bin" / "orca-ctl").resolve())
        base_ctl_env = os.environ.copy()
        base_ctl_env.update(
            {
                "ORCA_WEB_URL": f"http://{self.host}:{self.port}",
                "ORCA_WEB_TOKEN": self.auth_token,
                "ORCA_WEB_SESSION_ID": parent_sid,
                "HTTP_PROXY": "http://127.0.0.1:1",
                "HTTPS_PROXY": "http://127.0.0.1:1",
                "ALL_PROXY": "http://127.0.0.1:1",
            }
        )

        def run_ctl(args: List[str], session_id: Optional[str] = None) -> subprocess.CompletedProcess[str]:
            env = dict(base_ctl_env)
            if session_id is not None:
                env["ORCA_WEB_SESSION_ID"] = session_id
            return subprocess.run(
                [ctl_bin, *args],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )

        help_proc = run_ctl(["--help"])
        self.assertEqual(help_proc.returncode, 0)
        self.assertIn("Only dispatch, send, or create worktrees", help_proc.stdout)
        self.assertNotIn("worktree delete", help_proc.stdout)
        disp_help = run_ctl(["dispatch", "--help"])
        self.assertEqual(disp_help.returncode, 0)
        self.assertIn("orca-ctl dispatch --repo", disp_help.stdout)

        repos_proc = run_ctl(["repos"])
        self.assertEqual(repos_proc.returncode, 0, repos_proc.stderr)
        repos_data = json.loads(repos_proc.stdout)
        repo_names = [r["name"] for r in repos_data["repos"]]
        self.assertIn("demo-repo", repo_names)
        self.assertIn("service-api", repo_names)
        svc_entry = next(r for r in repos_data["repos"] if r["name"] == "service-api")
        self.assertTrue(svc_entry["worktrees"][0]["is_primary"])

        bad_repo_proc = run_ctl(["dispatch", "--repo", "no-such-repo", "--prompt", "hello"])
        self.assertNotEqual(bad_repo_proc.returncode, 0)
        bad_err = json.loads(bad_repo_proc.stderr)
        self.assertIn("Available repos:", bad_err["error"])
        self.assertIn("demo-repo", bad_err["error"])
        self.assertIn("service-api", bad_err["error"])

        child1_id = ""
        child2_id = ""
        child3_id = ""
        wt_created_id = ""
        wt_extra_id = ""
        events_ws = RawWSClient(self.host, self.port, f"/ws/events?token={self.auth_token}")
        self.assertEqual(events_ws.status_code, 101)
        try:
            disp1 = run_ctl(
                [
                    "dispatch",
                    "--repo",
                    "service-api",
                    "--new-worktree",
                    "fix-bug",
                    "--agent",
                    "codex",
                    "--prompt",
                    "Fix auth bug in service-api",
                ]
            )
            self.assertEqual(disp1.returncode, 0, disp1.stderr)
            d1 = json.loads(disp1.stdout)
            child1 = d1["session"]
            child1_id = child1["id"]
            wt_created = d1["worktree"]
            wt_created_id = wt_created["id"]
            self.assertEqual(d1["repo"]["id"], repo2_id)
            self.assertEqual(wt_created["name"], "fix-bug")
            self.assertEqual(wt_created["branch"], "fix-bug")
            self.assertTrue(Path(wt_created["path"]).is_dir())
            self.assertEqual(child1["permission_mode"], "full")
            self.assertEqual(child1["parent_session_id"], parent_sid)
            self.assertNotIn("orca_ctl_enabled", child1)

            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                _, _, c1_state = self.request("GET", f"/api/sessions/{child1_id}/messages")
                if c1_state["session"]["status"] == "idle" and any(
                    m["role"] == "assistant" and "Fix auth bug" in m["content"] for m in c1_state["messages"]
                ):
                    break
                time.sleep(0.05)

            _, _, parent_state = self.request("GET", f"/api/sessions/{parent_sid}/messages")
            dispatch_msgs = [m for m in parent_state["messages"] if m["kind"] == "dispatch"]
            self.assertEqual(len(dispatch_msgs), 1)
            dmsg = dispatch_msgs[0]
            self.assertEqual(dmsg["role"], "system")
            self.assertEqual(dmsg["metadata"]["child_session_id"], child1_id)
            self.assertEqual(dmsg["metadata"]["repo_id"], repo2_id)
            self.assertEqual(dmsg["metadata"]["repo_name"], "service-api")
            self.assertEqual(dmsg["metadata"]["worktree_id"], wt_created_id)
            self.assertEqual(dmsg["metadata"]["worktree_name"], "fix-bug")
            self.assertEqual(dmsg["metadata"]["branch"], "fix-bug")
            self.assertEqual(dmsg["metadata"]["agent_type"], "codex")

            disp2 = run_ctl(
                ["dispatch", "--repo", "service-api", "--prompt", "Depth 2 task"],
                session_id=child1_id,
            )
            self.assertEqual(disp2.returncode, 0, disp2.stderr)
            child2_id = json.loads(disp2.stdout)["session"]["id"]

            disp3 = run_ctl(
                ["dispatch", "--repo", "service-api", "--prompt", "Depth 3 decentralized task"],
                session_id=child2_id,
            )
            self.assertEqual(disp3.returncode, 0, disp3.stderr)
            d3_out = json.loads(disp3.stdout)
            child3_id = d3_out["session"]["id"]
            self.assertEqual(d3_out["session"]["parent_session_id"], child2_id)

            disp_bad_branch = run_ctl(
                ["dispatch", "--repo", "service-api", "--branch", "orphan-branch", "--prompt", "Should fail"],
                session_id=parent_sid,
            )
            self.assertNotEqual(disp_bad_branch.returncode, 0)
            bad_branch_err = json.loads(disp_bad_branch.stderr)
            self.assertEqual(bad_branch_err["status_code"], 400)
            self.assertIn("new_worktree", bad_branch_err["error"])

            sess_proc = run_ctl(["sessions", "--repo", "service-api"])
            self.assertEqual(sess_proc.returncode, 0, sess_proc.stderr)
            listed_ids = [s["id"] for s in json.loads(sess_proc.stdout)["sessions"]]
            self.assertIn(child1_id, listed_ids)
            self.assertIn(child2_id, listed_ids)
            self.assertIn(child3_id, listed_ids)
            self.assertNotIn(parent_sid, listed_ids)

            send_proc = run_ctl(["send", child1_id, "--prompt", "Follow-up via ctl"])
            self.assertEqual(send_proc.returncode, 0, send_proc.stderr)
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                _, _, c1_after = self.request("GET", f"/api/sessions/{child1_id}/messages")
                if c1_after["session"]["status"] == "idle" and any(
                    "Follow-up via ctl" in m["content"] and m["role"] == "assistant"
                    for m in c1_after["messages"]
                ):
                    break
                time.sleep(0.05)

            stat_proc = run_ctl(["status", child1_id, "--tail", "3"])
            self.assertEqual(stat_proc.returncode, 0, stat_proc.stderr)
            stat_data = json.loads(stat_proc.stdout)
            self.assertEqual(stat_data["session"]["id"], child1_id)
            self.assertEqual(stat_data["returned_messages"], 3)
            self.assertEqual(stat_data["total_conversation_messages"], 5)
            self.assertEqual(len(stat_data["recent_messages"]), 3)
            self.assertTrue(
                any("Follow-up via ctl" in m["content"] for m in stat_data["recent_messages"])
            )

            while True:
                try:
                    ev = events_ws.recv_json(timeout=0.05)
                except Exception:
                    break
                if ev is None:
                    break
            wt_create_proc = run_ctl(
                ["worktree", "create", "--repo", "service-api", "--name", "extra-wt", "--branch", "feat/extra-wt"]
            )
            self.assertEqual(wt_create_proc.returncode, 0, wt_create_proc.stderr)
            wt_extra_id = json.loads(wt_create_proc.stdout)["worktree"]["id"]
            wt_evs = self.drain_until(
                events_ws,
                lambda msg, _: msg.get("type") == "sessions_changed",
                timeout=2.0,
            )
            self.assertTrue(
                any(ev.get("type") == "sessions_changed" for ev in wt_evs),
                "POST /api/repos/<id>/worktrees must broadcast sessions_changed",
            )

            wt_del_proc = run_ctl(["worktree", "delete", wt_extra_id, "--force"])
            self.assertNotEqual(wt_del_proc.returncode, 0)
        finally:
            events_ws.close()
            if child3_id:
                self.request("DELETE", f"/api/sessions/{child3_id}")
            if child2_id:
                self.request("DELETE", f"/api/sessions/{child2_id}")
            if child1_id:
                self.request("DELETE", f"/api/sessions/{child1_id}")
            if wt_extra_id:
                self.request("DELETE", f"/api/worktrees/{wt_extra_id}?force=true")
            if wt_created_id:
                self.request("DELETE", f"/api/worktrees/{wt_created_id}?force=true")
            self.request("DELETE", f"/api/sessions/{parent_sid}")
            self.request("DELETE", f"/api/repos/{repo2_id}")

    def test_orca_ctl_adversarial_fixes_pty_isolation_symlink_path_codex_exec_and_validation(self) -> None:
        env_out = self.tmp_dir / "pty_disabled_env.txt"
        st_pty, _, pty_body = self.request(
            "POST",
            "/api/sessions",
            body={
                "worktree_id": self.wt_id,
                "agent_type": "custom",
                "command": f"/bin/sh -c 'env > {env_out}; sleep 1'",
            },
        )
        self.assertEqual(st_pty, 201)
        pty_sid = pty_body["session"]["id"]
        self.assertNotIn("orca_ctl_enabled", pty_body["session"])
        try:
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and not env_out.is_file():
                time.sleep(0.05)
            dumped = env_out.read_text(encoding="utf-8") if env_out.is_file() else ""
            self.assertNotIn("ORCA_WEB_TOKEN=", dumped)
            self.assertNotIn("ORCA_WEB_URL=", dumped)
            self.assertNotIn("ORCA_WEB_SESSION_ID=", dumped)
            self.assertNotIn(self.app._bin_dir, dumped)
        finally:
            self.request("DELETE", f"/api/sessions/{pty_sid}")

        ctl_bin = Path(__file__).resolve().parent.parent / "bin" / "orca-ctl"
        sym_ctl = self.tmp_dir / "symlinked-orca-ctl"
        sym_ctl.symlink_to(ctl_bin)
        sym_proc = subprocess.run([str(sym_ctl), "--help"], capture_output=True, text=True, check=False)
        self.assertEqual(sym_proc.returncode, 0, sym_proc.stderr)
        self.assertIn("dispatch", sym_proc.stdout)

        bad_url_proc = subprocess.run(
            [str(ctl_bin), "--url", "not-a-url", "repos"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(bad_url_proc.returncode, 0)
        self.assertIn("Invalid ORCA_WEB_URL", json.loads(bad_url_proc.stderr)["error"])

        bad_utf8 = self.tmp_dir / "bad_prompt.bin"
        bad_utf8.write_bytes(b"\xff\xfe\xfd")
        bad_file_proc = subprocess.run(
            [str(ctl_bin), "--url", f"http://{self.host}:{self.port}", "dispatch", "--repo", "x", "--prompt-file", str(bad_utf8)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(bad_file_proc.returncode, 0)
        self.assertIn("Failed to read prompt file", json.loads(bad_file_proc.stderr)["error"])

        _write_executable(
            self.fake_bin / "claude",
            "#!/usr/bin/python3\nimport sys\nprint('2.1.0 (Claude Code)')\n",
        )
        orig_path = os.environ.get("PATH", "")
        try:
            os.environ["PATH"] = f"{self.fake_bin}{os.pathsep}/usr/bin{os.pathsep}{self.app._bin_dir}"
            ctrl_env = self.app.build_agent_control_env("s1", "w1")
            self.assertTrue(ctrl_env["PATH"].startswith(self.app._bin_dir))
            st_cl, _, cl_body = self.request(
                "POST",
                "/api/sessions",
                body={"worktree_id": self.wt_id, "agent_type": "claude", "env": {"PATH": ""}},
            )
            self.assertEqual(st_cl, 201, cl_body)
            cl_sid = cl_body["session"]["id"]
            try:
                live = self.app.chat_manager.get(cl_sid)
                assert live is not None
                self.assertEqual(live.adapter_env_overrides()["PATH"], self.app._bin_dir)
            finally:
                self.request("DELETE", f"/api/sessions/{cl_sid}")
        finally:
            os.environ["PATH"] = orig_path

        _write_executable(
            self.fake_bin / "codex",
            "#!/usr/bin/python3\nimport sys\nprint('codex-cli 0.173.0')\n",
        )
        st_cx, _, cx_body = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "codex"},
        )
        self.assertEqual(st_cx, 201)
        cx_sid = cx_body["session"]["id"]
        try:
            cx_live = self.app.chat_manager.get(cx_sid)
            assert cx_live is not None
            exec_adapter = CodexExecAdapter(cx_live, env_overrides=cx_live.adapter_env_overrides())
            argv = exec_adapter._build_argv()
            self.assertTrue(any(a.startswith("developer_instructions=") for a in argv))
            self.assertTrue(any(a.startswith("shell_environment_policy.set.ORCA_WEB_URL=") for a in argv))
            self.request("PATCH", "/api/settings", body={"orca_ctl_enabled": False})
            exec_adapter_off = CodexExecAdapter(cx_live, env_overrides=cx_live.adapter_env_overrides())
            argv_off = exec_adapter_off._build_argv()
            self.assertFalse(any(a.startswith("developer_instructions=") for a in argv_off))
            self.assertFalse(any(a.startswith("shell_environment_policy.set.ORCA_WEB_URL=") for a in argv_off))
        finally:
            self.request("PATCH", "/api/settings", body={"orca_ctl_enabled": True})
            self.request("DELETE", f"/api/sessions/{cx_sid}")

        st_null, _, null_body = self.request(
            "POST",
            "/api/dispatch",
            body={
                "repo": self.repo_id,
                "new_worktree": "wt-null-check",
                "agent_type": "claude",
                "model": "claude-sonnet\x00bad",
                "prompt": "hi",
            },
        )
        self.assertEqual(st_null, 400)
        self.assertIn("null", null_body["error"].lower())

    def test_ctl_slash_command_rewrite_steer_validation_and_refined_hint(self) -> None:
        pointer = build_orca_ctl_pointer()
        skill_file = Path(orca_ctl_skill_path())
        self.assertTrue(skill_file.is_file(), f"Expected skill file at {skill_file}")
        skill_text = skill_file.read_text(encoding="utf-8")
        self.assertNotIn("orca web", pointer.lower())
        self.assertNotIn("orca web", skill_text.lower())
        self.assertIn("built-in subagents", pointer)
        self.assertIn(str(skill_file), pointer)
        self.assertIn("ORCA_WEB_PARENT_SESSION_ID", pointer)

        received_log = self.tmp_dir / "ctl_claude_received.jsonl"
        _write_executable(
            self.fake_bin / "claude",
            f"""#!/usr/bin/python3
import json, sys, time
log_path = {str(received_log)!r}
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    if msg.get("type") == "user":
        content = msg.get("message", {{}}).get("content", "")
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({{"content": content}}) + "\\n")
        if "HOLD_TURN" in str(content):
            time.sleep(0.5)
        print(json.dumps({{"type": "system", "subtype": "init", "session_id": "cl-ctl-1", "model": "claude-sonnet-5-5"}}), flush=True)
        print(json.dumps({{"type": "assistant", "message": {{"id": "m1", "model": "claude-sonnet-5-5", "content": [{{"type": "text", "text": "ack"}}], "usage": {{"input_tokens": 10, "output_tokens": 5}}}}}}), flush=True)
        print(json.dumps({{"type": "result", "subtype": "success", "session_id": "cl-ctl-1", "usage": {{"input_tokens": 10, "output_tokens": 5}}}}), flush=True)
""",
        )

        st_on, _, on_body = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude"},
        )
        self.assertEqual(st_on, 201)
        sid_on = on_body["session"]["id"]

        st_off, _, off_body = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude"},
        )
        self.assertEqual(st_off, 201)
        sid_off = off_body["session"]["id"]

        try:
            st_empty, _, empty_body = self.request(
                "POST", f"/api/sessions/{sid_on}/messages", body={"text": "/ctl   "}
            )
            self.assertEqual(st_empty, 400)
            self.assertIn("Usage: /ctl", empty_body["error"])
            _, _, msgs_after_empty = self.request("GET", f"/api/sessions/{sid_on}/messages")
            self.assertEqual(msgs_after_empty["messages"], [])

            st_send, _, sent_body = self.request(
                "POST",
                f"/api/sessions/{sid_on}/messages",
                body={"text": "/ctl HOLD_TURN fix yfa-env bug"},
            )
            self.assertEqual(st_send, 202)
            self.assertEqual(sent_body["message"]["content"], "/ctl HOLD_TURN fix yfa-env bug")
            self.assertEqual(sent_body["session"]["title"], "HOLD_TURN fix yfa-env bug")

            st_steer, _, steer_body = self.request(
                "POST",
                f"/api/sessions/{sid_on}/steer",
                body={"text": "/ctl also check status"},
            )
            self.assertEqual(st_steer, 202)
            self.assertEqual(steer_body["message"]["content"], "/ctl also check status")

            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                _, _, cur = self.request("GET", f"/api/sessions/{sid_on}/messages")
                if cur["session"]["status"] == "idle" and received_log.is_file():
                    lines = [json.loads(l)["content"] for l in received_log.read_text().splitlines() if l.strip()]
                    if len(lines) >= 2:
                        break
                time.sleep(0.05)

            sent_lines = [json.loads(l)["content"] for l in received_log.read_text().splitlines() if l.strip()]
            self.assertEqual(
                sent_lines[0],
                f"[orca-ctl] Read `{orca_ctl_skill_path()}` and use `orca-ctl` to handle this request:\nHOLD_TURN fix yfa-env bug",
            )
            self.assertEqual(
                sent_lines[1],
                f"[orca-ctl] Read `{orca_ctl_skill_path()}` and use `orca-ctl` to handle this request:\nalso check status",
            )
            self.assertNotIn("orca web", sent_lines[0].lower())
            self.assertFalse(sent_lines[0].startswith("/"))

            st_disable, _, _ = self.request(
                "PATCH", "/api/settings", body={"orca_ctl_enabled": False}
            )
            self.assertEqual(st_disable, 200)

            st_dis, _, dis_body = self.request(
                "POST", f"/api/sessions/{sid_off}/messages", body={"text": "/ctl list repos"}
            )
            self.assertEqual(st_dis, 400)
            self.assertIn("orca-ctl is disabled", dis_body["error"])
            _, _, msgs_after_dis = self.request("GET", f"/api/sessions/{sid_off}/messages")
            self.assertEqual(msgs_after_dis["messages"], [])

            st_nonctl, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid_off}/messages",
                body={"text": "/ctlfoo normal text"},
            )
            self.assertEqual(st_nonctl, 202)
            deadline2 = time.monotonic() + 5.0
            while time.monotonic() < deadline2:
                lines2 = [json.loads(l)["content"] for l in received_log.read_text().splitlines() if l.strip()]
                if len(lines2) >= 3:
                    break
                time.sleep(0.05)
            lines2 = [json.loads(l)["content"] for l in received_log.read_text().splitlines() if l.strip()]
            self.assertEqual(lines2[2], "/ctlfoo normal text")
        finally:
            self.request("PATCH", "/api/settings", body={"orca_ctl_enabled": True})
            self.request("DELETE", f"/api/sessions/{sid_on}")
            self.request("DELETE", f"/api/sessions/{sid_off}")

    def test_two_tier_permission_migration_validation_and_dispatch_defaults(self) -> None:
        legacy_db = self.tmp_dir / "legacy_perms.db"
        conn = sqlite3.connect(str(legacy_db))
        try:
            conn.executescript(
                """
                CREATE TABLE repos (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    path TEXT NOT NULL UNIQUE,
                    default_branch TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE worktrees (
                    id TEXT PRIMARY KEY,
                    repo_id TEXT NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    path TEXT NOT NULL UNIQUE,
                    branch TEXT NOT NULL,
                    is_main INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE sessions (
                    id TEXT PRIMARY KEY,
                    worktree_id TEXT NOT NULL REFERENCES worktrees(id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    agent_type TEXT NOT NULL,
                    command TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    tmux_session TEXT,
                    env_overrides_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'chat',
                    permission_mode TEXT
                );
                INSERT INTO repos VALUES ('r1', 'demo', '/tmp/demo', 'main', '2026-01-01T00:00:00Z');
                INSERT INTO worktrees VALUES ('w1', 'r1', 'main', '/tmp/demo', 'main', 1, '2026-01-01T00:00:00Z');
                INSERT INTO sessions VALUES ('s_plan', 'w1', 'Plan', 'claude', 'claude', '/tmp/demo', NULL, '{}', '2026-01-01T00:00:00Z', 'chat', 'plan');
                INSERT INTO sessions VALUES ('s_def', 'w1', 'Def', 'claude', 'claude', '/tmp/demo', NULL, '{}', '2026-01-01T00:00:00Z', 'chat', 'default');
                INSERT INTO sessions VALUES ('s_acc', 'w1', 'Acc', 'codex', 'codex', '/tmp/demo', NULL, '{}', '2026-01-01T00:00:00Z', 'chat', 'acceptEdits');
                INSERT INTO sessions VALUES ('s_ro', 'w1', 'RO', 'codex', 'codex', '/tmp/demo', NULL, '{}', '2026-01-01T00:00:00Z', 'chat', 'read_only');
                INSERT INTO sessions VALUES ('s_null', 'w1', 'Null', 'codex', 'codex', '/tmp/demo', NULL, '{}', '2026-01-01T00:00:00Z', 'chat', NULL);
                """
            )
            conn.commit()
        finally:
            conn.close()

        expected_modes = {
            "s_plan": "read_only",
            "s_def": "full",
            "s_acc": "full",
            "s_ro": "read_only",
            "s_null": "full",
        }
        for _ in range(2):
            migrated_store = Store(str(legacy_db))
            try:
                for sid_key, expected in expected_modes.items():
                    rec = migrated_store.get_session(sid_key)
                    self.assertIsNotNone(rec)
                    assert rec is not None
                    self.assertEqual(rec.permission_mode, expected)
            finally:
                migrated_store.close()

        _write_executable(
            self.fake_bin / "claude",
            """#!/usr/bin/python3
import json, sys

if sys.argv[1:] == ["--version"]:
    print("2.1.302 (Claude Code)", flush=True)
    sys.exit(0)
if sys.argv[1:] == ["--help"]:
    print("--input-format stream-json --output-format stream-json --permission-prompt-tool", flush=True)
    sys.exit(0)
for line in sys.stdin:
    if not line.strip():
        continue
    obj = json.loads(line)
    if obj.get("type") == "user":
        sys.stdout.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}}) + "\\n")
        sys.stdout.write(json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": "cl_perm_1"}) + "\\n")
        sys.stdout.flush()
""",
        )

        for bad_mode in ("default", "acceptEdits", "bypassPermissions", 123):
            st_bad, _, _ = self.request(
                "POST",
                "/api/sessions",
                body={"worktree_id": self.wt_id, "agent_type": "claude", "permission_mode": bad_mode},
            )
            self.assertEqual(st_bad, 400, f"Expected 400 for invalid permission_mode={bad_mode!r}")

        st_alias, _, alias_body = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude", "permission_mode": "plan"},
        )
        self.assertEqual(st_alias, 201)
        alias_sid = alias_body["session"]["id"]
        self.assertEqual(alias_body["session"]["permission_mode"], "read_only")

        child_default_id = ""
        child_ro_id = ""
        try:
            st_bad_patch, _, _ = self.request(
                "PATCH",
                f"/api/sessions/{alias_sid}",
                body={"permission_mode": "acceptEdits"},
            )
            self.assertEqual(st_bad_patch, 400)

            st_d1, _, d1 = self.request(
                "POST",
                "/api/dispatch",
                body={
                    "repo": self.repo_id,
                    "agent_type": "claude",
                    "parent_session_id": alias_sid,
                    "prompt": "Default full child from read_only parent",
                },
            )
            self.assertEqual(st_d1, 201)
            child_default_id = d1["session"]["id"]
            self.assertEqual(d1["session"]["permission_mode"], "full")

            st_d2, _, d2 = self.request(
                "POST",
                "/api/dispatch",
                body={
                    "repo": self.repo_id,
                    "agent_type": "claude",
                    "parent_session_id": alias_sid,
                    "permission_mode": "read_only",
                    "prompt": "Explicit read_only child",
                },
            )
            self.assertEqual(st_d2, 201)
            child_ro_id = d2["session"]["id"]
            self.assertEqual(d2["session"]["permission_mode"], "read_only")

            st_d_bad, _, _ = self.request(
                "POST",
                "/api/dispatch",
                body={
                    "repo": self.repo_id,
                    "agent_type": "claude",
                    "permission_mode": "default",
                    "prompt": "Invalid mode dispatch",
                },
            )
            self.assertEqual(st_d_bad, 400)
        finally:
            if child_ro_id:
                self.request("DELETE", f"/api/sessions/{child_ro_id}")
            if child_default_id:
                self.request("DELETE", f"/api/sessions/{child_default_id}")
            self.request("DELETE", f"/api/sessions/{alias_sid}")

    def test_orca_ctl_skill_defaults_status_filtering_and_sender_attribution(self) -> None:
        from unittest.mock import patch

        ctl_bin = (Path(__file__).resolve().parent.parent / "bin" / "orca-ctl").resolve()
        first_line = ctl_bin.read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(first_line, "#!/usr/bin/env python3")

        skill_path = Path(orca_ctl_skill_path())
        self.assertTrue(skill_path.is_file())
        self.assertNotIn("orca web", skill_path.read_text(encoding="utf-8").lower())
        self.assertNotIn("orca web", build_orca_ctl_pointer().lower())

        codex_log = self.tmp_dir / "ctl_redesign_codex.jsonl"
        _write_executable(
            self.fake_bin / "codex",
            f"""#!/usr/bin/env python3
import json, os, sys, time

LOG = {str(codex_log)!r}
args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.180.0", flush=True)
    sys.exit(0)
if args == ["app-server", "--help"]:
    print("Usage: codex app-server", flush=True)
    sys.exit(0)

def record(entry):
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

record({{
    "kind": "spawn",
    "session_id": os.environ.get("ORCA_WEB_SESSION_ID"),
    "parent_session_id": os.environ.get("ORCA_WEB_PARENT_SESSION_ID"),
    "worktree_id": os.environ.get("ORCA_WEB_WORKTREE_ID"),
}})

tid = f"thr_redesign_{{os.getpid()}}"
turn_n = 0
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method = msg.get("method")
    rpc_id = msg.get("id")
    if method == "initialize":
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"serverInfo": {{"name": "codex"}}}}}})
    elif method in ("thread/start", "thread/resume"):
        record({{"kind": method, "params": msg.get("params") or {{}}}})
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"thread": {{"id": tid, "model": "gpt-5.4"}}}}}})
    elif method == "turn/start":
        turn_n += 1
        params = msg.get("params") or {{}}
        prompt_text = "".join(
            str(it.get("text") or "")
            for it in (params.get("input") or [])
            if isinstance(it, dict) and it.get("type") == "text"
        )
        turn_id = f"turn_{{turn_n}}"
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{"turn": {{"id": turn_id}}}}}})
        emit({{"jsonrpc": "2.0", "method": "turn/started", "params": {{"threadId": tid, "turn": {{"id": turn_id}}}}}})
        if "HOLD_STEER" in prompt_text:
            time.sleep(0.25)
        emit({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"threadId": tid, "item": {{"id": f"am_{{turn_n}}", "type": "agentMessage", "text": f"Ack: {{prompt_text}}"}}}}}})
        emit({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"threadId": tid, "turn": {{"id": turn_id, "status": "completed"}}}}}})
    elif method == "turn/steer":
        record({{"kind": "turn/steer", "params": msg.get("params") or {{}}}})
        emit({{"jsonrpc": "2.0", "id": rpc_id, "result": {{}}}})
""",
        )
        _write_executable(
            self.fake_bin / "claude",
            """#!/usr/bin/env python3
import json, sys
if sys.argv[1:] == ["--version"]:
    print("2.1.302 (Claude Code)", flush=True)
    sys.exit(0)
for line in sys.stdin:
    if not line.strip():
        continue
    obj = json.loads(line)
    if obj.get("type") == "user":
        sys.stdout.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "claude ok"}]}}) + "\\n")
        sys.stdout.write(json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": "cl_redesign_1"}) + "\\n")
        sys.stdout.flush()
""",
        )

        def run_ctl(
            args: List[str],
            *,
            session_id: Optional[str] = None,
            worktree_id: Optional[str] = None,
        ) -> subprocess.CompletedProcess[str]:
            env = os.environ.copy()
            env["ORCA_WEB_URL"] = f"http://{self.host}:{self.port}"
            env["ORCA_WEB_TOKEN"] = self.auth_token
            env.pop("ORCA_WEB_SESSION_ID", None)
            env.pop("ORCA_WEB_WORKTREE_ID", None)
            if session_id is not None:
                env["ORCA_WEB_SESSION_ID"] = session_id
            if worktree_id is not None:
                env["ORCA_WEB_WORKTREE_ID"] = worktree_id
            return subprocess.run(
                [str(ctl_bin), *args],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )

        wt_help = run_ctl(["worktree"])
        self.assertEqual(wt_help.returncode, 2)
        self.assertIn("usage: orca-ctl worktree", wt_help.stderr)
        self.assertIn("create", wt_help.stderr)
        self.assertNotIn("delete", wt_help.stderr)

        wt_del = run_ctl(["worktree", "delete", self.wt_id])
        self.assertNotEqual(wt_del.returncode, 0)

        wt_no_repo = run_ctl(["worktree", "create", "--branch", "orphan-wt"])
        self.assertNotEqual(wt_no_repo.returncode, 0)
        self.assertIn("ORCA_WEB_WORKTREE_ID", json.loads(wt_no_repo.stderr)["error"])

        disp_no_ctx = run_ctl(["dispatch", "--prompt", "missing repo and caller"])
        self.assertNotEqual(disp_no_ctx.returncode, 0)
        self.assertEqual(json.loads(disp_no_ctx.stderr)["status_code"], 400)

        wt_feat_id = ""
        parent_sid = ""
        child_same_id = ""
        child_claude_id = ""
        pty_sid = ""
        try:
            wt_create = run_ctl(["worktree", "create", "--branch", "feat-current"], worktree_id=self.wt_id)
            self.assertEqual(wt_create.returncode, 0, wt_create.stderr)
            wt_feat = json.loads(wt_create.stdout)["worktree"]
            wt_feat_id = wt_feat["id"]
            self.assertEqual(wt_feat["branch"], "feat-current")

            st_p, _, p_body = self.request(
                "POST",
                "/api/sessions",
                body={
                    "worktree_id": wt_feat_id,
                    "agent_type": "codex",
                    "model": "gpt-5.4",
                    "reasoning_effort": "high",
                    "title": "Feature Lead",
                },
            )
            self.assertEqual(st_p, 201)
            parent_sid = p_body["session"]["id"]

            st_pty, _, pty_body = self.request(
                "POST",
                "/api/sessions",
                body={
                    "worktree_id": wt_feat_id,
                    "agent_type": "custom",
                    "command": "/bin/sh",
                    "title": "Feature Shell",
                },
            )
            self.assertEqual(st_pty, 201)
            pty_sid = pty_body["session"]["id"]

            disp_same = run_ctl(
                ["dispatch", "--prompt", "Review current feature branch"],
                session_id=parent_sid,
                worktree_id=wt_feat_id,
            )
            self.assertEqual(disp_same.returncode, 0, disp_same.stderr)
            d_same = json.loads(disp_same.stdout)
            child_same_id = d_same["session"]["id"]
            self.assertEqual(d_same["repo"]["id"], self.repo_id)
            self.assertEqual(d_same["worktree"]["id"], wt_feat_id)
            self.assertEqual(d_same["session"]["agent_type"], "codex")
            self.assertEqual(d_same["session"]["model"], "gpt-5.4")
            self.assertEqual(d_same["session"]["reasoning_effort"], "high")
            self.assertEqual(d_same["session"]["parent_session_id"], parent_sid)

            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                _, _, cur = self.request("GET", f"/api/sessions/{child_same_id}/messages")
                if cur["session"]["status"] == "idle" and any(
                    m["role"] == "assistant" for m in cur["messages"]
                ):
                    break
                time.sleep(0.05)

            codex_entries = [
                json.loads(line)
                for line in codex_log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            spawns = [e for e in codex_entries if e["kind"] == "spawn" and e["session_id"] == child_same_id]
            self.assertEqual(len(spawns), 1)
            self.assertEqual(spawns[0]["parent_session_id"], parent_sid)
            starts = [e for e in codex_entries if e["kind"] == "thread/start"]
            self.assertEqual(
                starts[0]["params"]["config"]["shell_environment_policy.set.ORCA_WEB_PARENT_SESSION_ID"],
                parent_sid,
            )

            disp_claude = run_ctl(
                ["dispatch", "--agent", "claude", "--prompt", "Cross-agent check"],
                session_id=parent_sid,
                worktree_id=wt_feat_id,
            )
            self.assertEqual(disp_claude.returncode, 0, disp_claude.stderr)
            d_claude = json.loads(disp_claude.stdout)
            child_claude_id = d_claude["session"]["id"]
            self.assertEqual(d_claude["worktree"]["id"], wt_feat_id)
            self.assertEqual(d_claude["session"]["agent_type"], "claude")
            self.assertEqual(d_claude["session"]["model"], "")
            self.assertEqual(d_claude["session"]["reasoning_effort"], "")

            with patch("orca_web.git_service.get_dirty_count", side_effect=AssertionError("git status storm")):
                repos_proc = run_ctl(["repos"])
                self.assertEqual(repos_proc.returncode, 0, repos_proc.stderr)
                sess_chat = run_ctl(["sessions"])
                self.assertEqual(sess_chat.returncode, 0, sess_chat.stderr)
                sess_all = run_ctl(["sessions", "--all-modes"])
                self.assertEqual(sess_all.returncode, 0, sess_all.stderr)

            chat_list = json.loads(sess_chat.stdout)["sessions"]
            chat_ids = {s["id"] for s in chat_list}
            self.assertIn(parent_sid, chat_ids)
            self.assertIn(child_same_id, chat_ids)
            self.assertNotIn(pty_sid, chat_ids)
            parent_item = next(s for s in chat_list if s["id"] == parent_sid)
            self.assertEqual(parent_item["repo_name"], "demo-repo")
            self.assertEqual(parent_item["worktree_name"], wt_feat["name"])
            self.assertEqual(parent_item["branch"], "feat-current")
            self.assertEqual(parent_item["mode"], "chat")

            all_list = json.loads(sess_all.stdout)["sessions"]
            all_ids = {s["id"] for s in all_list}
            self.assertIn(pty_sid, all_ids)
            pty_item = next(s for s in all_list if s["id"] == pty_sid)
            self.assertEqual(pty_item["mode"], "terminal")

            send_proc = run_ctl(["send", child_same_id, "--prompt", "HOLD_STEER normal message"], session_id=parent_sid)
            self.assertEqual(send_proc.returncode, 0, send_proc.stderr)
            sent_msg = json.loads(send_proc.stdout)["message"]
            self.assertEqual(sent_msg["metadata"]["source"], "orca-ctl")
            self.assertEqual(sent_msg["metadata"]["from_session_id"], parent_sid)
            self.assertEqual(sent_msg["metadata"]["from_session_title"], "Feature Lead")

            steer_proc = run_ctl(
                ["send", child_same_id, "--steer", "--prompt", "Steer note"],
                session_id=parent_sid,
            )
            self.assertEqual(steer_proc.returncode, 0, steer_proc.stderr)
            steered_msg = json.loads(steer_proc.stdout)["message"]
            self.assertTrue(steered_msg["metadata"]["steered"])
            self.assertEqual(steered_msg["metadata"]["source"], "orca-ctl")
            self.assertEqual(steered_msg["metadata"]["from_session_id"], parent_sid)
            self.assertEqual(steered_msg["metadata"]["from_session_title"], "Feature Lead")

            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                _, _, cur = self.request("GET", f"/api/sessions/{child_same_id}/messages")
                if cur["session"]["status"] == "idle":
                    break
                time.sleep(0.05)

            for idx in range(20):
                self.app.store.append_chat_message(
                    session_id=parent_sid,
                    role="user" if idx % 2 == 0 else "assistant",
                    kind="text",
                    content=f"Turn text {idx}",
                )
            self.app.store.append_chat_message(
                session_id=parent_sid,
                role="assistant",
                kind="thinking",
                content="hidden chain of thought",
            )
            self.app.store.append_chat_message(
                session_id=parent_sid,
                role="assistant",
                kind="tool_use",
                content="Run: ls",
            )
            self.app.store.append_chat_message(
                session_id=parent_sid,
                role="tool",
                kind="tool_result",
                content="file1.py",
            )
            long_text = "A" * 4500
            self.app.store.append_chat_message(
                session_id=parent_sid,
                role="assistant",
                kind="text",
                content=long_text,
            )

            stat_default = run_ctl(["status", parent_sid])
            self.assertEqual(stat_default.returncode, 0, stat_default.stderr)
            sd = json.loads(stat_default.stdout)
            self.assertEqual(sd["returned_messages"], 16)
            self.assertGreater(sd["total_conversation_messages"], 16)
            kinds = {m["kind"] for m in sd["recent_messages"]}
            self.assertFalse(kinds & {"thinking", "tool_use", "tool_result"})
            last_msg = sd["recent_messages"][-1]
            self.assertTrue(last_msg["truncated"])
            self.assertEqual(last_msg["original_chars"], 4500)
            self.assertTrue(last_msg["content"].endswith("\n... [truncated]"))
            self.assertEqual(len(last_msg["content"]), 4000 + len("\n... [truncated]"))

            stat_tools = run_ctl(["status", parent_sid, "--include-tools", "--tail", "10"])
            self.assertEqual(stat_tools.returncode, 0, stat_tools.stderr)
            st_data = json.loads(stat_tools.stdout)
            tool_kinds = {m["kind"] for m in st_data["recent_messages"]}
            self.assertIn("thinking", tool_kinds)
            self.assertIn("tool_use", tool_kinds)
            self.assertIn("tool_result", tool_kinds)
        finally:
            if child_claude_id:
                self.request("DELETE", f"/api/sessions/{child_claude_id}")
            if child_same_id:
                self.request("DELETE", f"/api/sessions/{child_same_id}")
            if pty_sid:
                self.request("DELETE", f"/api/sessions/{pty_sid}")
            if parent_sid:
                self.request("DELETE", f"/api/sessions/{parent_sid}")
            if wt_feat_id:
                self.request("DELETE", f"/api/worktrees/{wt_feat_id}?force=true")


if __name__ == "__main__":
    unittest.main()
