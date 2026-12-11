from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import unittest
from typing import Any, Dict, List

from orca_lite.store import Store

from tests.fake_clis import write_claude_script, write_codex_script
from tests.helpers import ChatTestBase, RawWSClient, create_legacy_v1_db


def _drain_available(ws: RawWSClient, wait_seconds: float = 0.15) -> List[Dict[str, Any]]:
    collected: List[Dict[str, Any]] = []
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        remaining = max(0.01, deadline - time.monotonic())
        try:
            collected.append(ws.recv_json(timeout=min(0.05, remaining)))
        except OSError:
            break
    return collected


def _write_aside_mock_claude(bin_dir: Any, log_file: Any) -> None:
    write_claude_script(
        bin_dir,
        """
        pid = os.getpid()
        is_fork = "--fork-session" in args
        resume_sid = ""
        if "--resume" in args:
            idx = args.index("--resume")
            if idx + 1 < len(args):
                resume_sid = args[idx + 1]
        if is_fork:
            session_id = f"claude_aside_{pid}"
        elif resume_sid:
            session_id = resume_sid
        else:
            session_id = "claude_main_01"

        record({
            "kind": "spawn",
            "pid": pid,
            "argv": args,
            "session_id": session_id,
            "ORCA_LITE_URL": os.environ.get("ORCA_LITE_URL"),
            "ORCA_LITE_SESSION_ID": os.environ.get("ORCA_LITE_SESSION_ID"),
            "ORCA_LITE_WORKTREE_ID": os.environ.get("ORCA_LITE_WORKTREE_ID"),
            "ORCA_LITE_TOKEN": os.environ.get("ORCA_LITE_TOKEN"),
        })

        emit({
            "type": "system",
            "subtype": "init",
            "session_id": session_id,
            "model": "claude-sonnet-4-6",
        })

        turn = 0
        for msg in iter_stdin():
            record({"kind": "stdin", "pid": pid, "session_id": session_id, "msg": msg})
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
                        "duration_ms": 20,
                        "session_id": session_id,
                    })
                continue
            if mtype != "user":
                continue

            turn += 1
            utext = user_text(msg)
            if "HOLD_TURN" in utext:
                emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}})
                emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Holding..."}}})
                for wait_msg in iter_stdin():
                    if wait_msg.get("type") == "control_request" and (wait_msg.get("request") or {}).get("subtype") == "interrupt":
                        emit({"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}})
                        emit({
                            "type": "result",
                            "subtype": "interrupted",
                            "is_error": False,
                            "duration_ms": 20,
                            "session_id": session_id,
                        })
                        break
                continue

            reply = f"Reply({session_id}#{turn}): {utext}"
            emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}})
            emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": f"Reply({session_id}#{turn}): "}}})
            emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": utext}}})
            emit({"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}})
            emit({
                "type": "assistant",
                "uuid": f"uuid_{session_id}_{turn}",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": reply}],
                },
            })
            emit({
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "duration_ms": 50,
                "usage": {"input_tokens": 10, "output_tokens": 5},
                "session_id": session_id,
            })
        """,
        log_file=log_file,
    )


def _write_aside_mock_codex(bin_dir: Any, log_file: Any) -> None:
    write_codex_script(
        bin_dir,
        """
        pid = os.getpid()
        record({
            "kind": "spawn",
            "pid": pid,
            "argv": args,
            "ORCA_LITE_URL": os.environ.get("ORCA_LITE_URL"),
            "ORCA_LITE_SESSION_ID": os.environ.get("ORCA_LITE_SESSION_ID"),
        })
        thread_id = "thr_main_01"
        turn_counter = 0

        for msg in iter_stdin():
            method = msg.get("method")
            rpc_id = msg.get("id")
            params = msg.get("params") or {}
            record({"kind": "rpc", "pid": pid, "method": method, "params": params})

            if method == "initialize":
                rpc_ok(rpc_id, {"userAgent": "codex-mock"})
                continue
            if method == "initialized":
                continue
            if method == "thread/start":
                thread_id = "thr_main_01"
                rpc_ok(rpc_id, {"thread": {"id": thread_id, "model": "gpt-5.4"}})
                continue
            if method == "thread/fork":
                forked_id = f"thr_aside_fork_{pid}"
                rpc_ok(rpc_id, {"thread": {"id": forked_id, "model": "gpt-5.4"}})
                continue
            if method == "thread/resume":
                thread_id = str(params.get("threadId") or thread_id)
                rpc_ok(rpc_id, {"thread": {"id": thread_id, "model": "gpt-5.4"}})
                continue
            if method == "turn/start":
                turn_counter += 1
                tid = f"turn_{pid}_{turn_counter}"
                utext = prompt_text(params)
                rpc_ok(rpc_id, {"turn": {"id": tid, "status": "inProgress"}})
                rpc_ev("turn/started", {"threadId": thread_id, "turn": {"id": tid}})
                if "TRIGGER_USER_INPUT" in utext:
                    emit({
                        "jsonrpc": "2.0",
                        "id": 991,
                        "method": "item/tool/requestUserInput",
                        "params": {
                            "questions": [
                                {"id": "q1", "question": "Proceed with option A?"},
                            ],
                        },
                    })
                    for resp_msg in iter_stdin():
                        if resp_msg.get("id") == 991 and "result" in resp_msg:
                            record({"kind": "server_response", "pid": pid, "id": 991, "result": resp_msg["result"]})
                            break
                item_id = f"msg_{pid}_{turn_counter}"
                rpc_ev("item/started", {"threadId": thread_id, "turnId": tid, "item": {"type": "agentMessage", "id": item_id, "text": ""}})
                reply = f"Codex({thread_id}#{turn_counter}): {utext}"
                rpc_ev("item/agentMessage/delta", {"threadId": thread_id, "turnId": tid, "itemId": item_id, "delta": reply})
                rpc_ev("item/completed", {"threadId": thread_id, "turnId": tid, "item": {"type": "agentMessage", "id": item_id, "text": reply}})
                rpc_ev("turn/completed", {"threadId": thread_id, "turn": {"id": tid, "status": "completed"}})
                continue
            if rpc_id is not None:
                rpc_ok(rpc_id, {})
        """,
        log_file=log_file,
        require_app_server=True,
    )


class TestChatAside(ChatTestBase):
    def _create_chat_session(self, agent_type: str) -> str:
        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": agent_type, "permission_mode": "full"},
        )
        self.assertEqual(status, 201)
        return created["session"]["id"]

    def _run_main_turn(self, ws_chat: RawWSClient, sid: str, text: str) -> Dict[str, Any]:
        status, _, _ = self.request("POST", f"/api/sessions/{sid}/messages", body={"text": text})
        self.assertEqual(status, 202)
        self.drain_until(
            ws_chat,
            lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
            timeout=6.0,
        )
        st, _, state = self.request("GET", f"/api/sessions/{sid}/messages")
        self.assertEqual(st, 200)
        asst_msgs = [m for m in state["messages"] if m["role"] == "assistant" and m["kind"] == "text"]
        self.assertTrue(asst_msgs)
        return asst_msgs[-1]

    def test_claude_aside_lifecycle_streaming_reaper_resume_and_guards(self) -> None:
        log_file = self.tmp_dir / "claude_aside_log.jsonl"
        _write_aside_mock_claude(self.fake_bin, log_file)
        sid = self._create_chat_session("claude")

        ws_events = RawWSClient(self.host, self.port, f"/ws/events?token={self.auth_token}")
        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            snap = ws_chat.recv_json(timeout=3.0)
            self.assertEqual(snap["type"], "snapshot")
            self.assertEqual(snap["asides"], [])

            asst_msg = self._run_main_turn(ws_chat, sid, "Explain token validation")
            _drain_available(ws_events, wait_seconds=0.15)

            self.app.chat_manager.asides.idle_stop_seconds = 60.0
            st_create, _, created_body = self.request(
                "POST",
                f"/api/sessions/{sid}/asides",
                body={
                    "message_id": asst_msg["id"],
                    "quote": "token validation",
                    "prompt": "Why does this fail on empty tokens?",
                },
            )
            self.assertEqual(st_create, 201)
            aside = created_body["aside"]
            aside_id = aside["id"]
            self.assertEqual(aside["anchor_session_id"], sid)
            self.assertEqual(aside["anchor_message_id"], asst_msg["id"])
            self.assertEqual(aside["quote"], "token validation")
            self.assertGreaterEqual(len(aside["messages"]), 1)
            self.assertEqual(aside["messages"][0]["role"], "user")
            self.assertEqual(aside["messages"][0]["content"], "Why does this fail on empty tokens?")

            evs = self.drain_until(
                ws_chat,
                lambda msg, _: (
                    msg.get("type") == "aside_status"
                    and msg.get("aside_id") == aside_id
                    and msg.get("status") == "idle"
                ),
                timeout=6.0,
            )
            ev_types = [e.get("type") for e in evs]
            self.assertIn("aside_created", ev_types)
            self.assertIn("aside_message", ev_types)
            self.assertIn("aside_delta", ev_types)
            self.assertIn("aside_status", ev_types)
            self.assertTrue(
                any(e.get("type") == "aside_status" and e.get("status") == "running" for e in evs)
            )

            leaked_events = _drain_available(ws_events, wait_seconds=0.2)
            for ev in leaked_events:
                self.assertNotEqual(ev.get("session_id"), aside_id)
                self.assertNotEqual((ev.get("session") or {}).get("id"), aside_id)
                self.assertNotEqual(ev.get("type"), "sessions_changed")

            st_list, _, sessions_resp = self.request("GET", "/api/sessions")
            self.assertEqual(st_list, 200)
            listed_ids = [s["id"] for s in sessions_resp["sessions"]]
            self.assertIn(sid, listed_ids)
            self.assertNotIn(aside_id, listed_ids)

            st_repos, _, repos_resp = self.request("GET", "/api/repos?include_git_status=0")
            self.assertEqual(st_repos, 200)
            repo_sids = [
                s["id"]
                for r in repos_resp["repos"]
                for wt in r["worktrees"]
                for s in wt["sessions"]
            ]
            self.assertNotIn(aside_id, repo_sids)

            st_patch, _, _ = self.request("PATCH", f"/api/sessions/{aside_id}", body={"title": "Nope"})
            self.assertEqual(st_patch, 404)
            st_fork, _, _ = self.request("POST", f"/api/sessions/{aside_id}/fork", body={})
            self.assertEqual(st_fork, 404)
            st_msg, _, _ = self.request("POST", f"/api/sessions/{aside_id}/messages", body={"text": "hi"})
            self.assertEqual(st_msg, 404)
            st_del_top, _, _ = self.request("DELETE", f"/api/sessions/{aside_id}")
            self.assertEqual(st_del_top, 404)

            ws_pty_aside = RawWSClient(self.host, self.port, f"/ws/sessions/{aside_id}?token={self.auth_token}")
            try:
                self.assertEqual(ws_pty_aside.status_code, 404)
            finally:
                ws_pty_aside.close()

            with self.assertRaises(ValueError):
                self.app.store.update_session(aside_id, aside_quote="mutated")

            ws_reconnect = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
            try:
                snap2 = ws_reconnect.recv_json(timeout=3.0)
                self.assertEqual(len(snap2["asides"]), 1)
                self.assertEqual(snap2["asides"][0]["id"], aside_id)
                self.assertEqual(snap2["asides"][0]["quote"], "token validation")
                aside_roles = [m["role"] for m in snap2["asides"][0]["messages"] if m["kind"] == "text"]
                self.assertEqual(aside_roles, ["user", "assistant"])
            finally:
                ws_reconnect.close()

            log_entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            aside_spawns = [e for e in log_entries if e["kind"] == "spawn" and "--fork-session" in e["argv"]]
            self.assertEqual(len(aside_spawns), 1)
            first_aside_spawn = aside_spawns[0]
            argv = first_aside_spawn["argv"]
            self.assertIn("--resume", argv)
            self.assertEqual(argv[argv.index("--resume") + 1], "claude_main_01")
            self.assertIn("--fork-session", argv)
            self.assertIn("--tools", argv)
            self.assertEqual(argv[argv.index("--tools") + 1], "Read,Glob,Grep")
            self.assertIn("--strict-mcp-config", argv)
            self.assertNotIn("--mcp-config", argv)
            self.assertIn("--dangerously-skip-permissions", argv)
            self.assertNotIn("--permission-prompt-tool", argv)
            self.assertNotIn("--permission-mode", argv)
            self.assertNotIn("--append-system-prompt", argv)
            self.assertIsNone(first_aside_spawn["ORCA_LITE_URL"])
            self.assertIsNone(first_aside_spawn["ORCA_LITE_SESSION_ID"])
            self.assertIsNone(first_aside_spawn["ORCA_LITE_WORKTREE_ID"])
            self.assertIsNone(first_aside_spawn["ORCA_LITE_TOKEN"])

            aside_stdin_1 = next(
                e for e in log_entries
                if e["kind"] == "stdin"
                and e["pid"] == first_aside_spawn["pid"]
                and e["msg"].get("type") == "user"
            )
            sent_content = aside_stdin_1["msg"]["message"]["content"]
            self.assertEqual(
                sent_content,
                "Regarding this excerpt from your previous response:\n> token validation\n\nWhy does this fail on empty tokens?",
            )

            self.app.chat_manager.asides.idle_stop_seconds = 0.08
            st_follow1, _, follow1 = self.request(
                "POST",
                f"/api/sessions/{sid}/asides/{aside_id}/messages",
                body={"text": "Follow-up while live"},
            )
            self.assertEqual(st_follow1, 200)
            self.assertEqual(follow1["message"]["content"], "Follow-up while live")
            self.drain_until(
                ws_chat,
                lambda msg, _: (
                    msg.get("type") == "aside_status"
                    and msg.get("aside_id") == aside_id
                    and msg.get("status") == "idle"
                ),
                timeout=6.0,
            )

            entries_after_live = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            spawns_after_live = [e for e in entries_after_live if e["kind"] == "spawn"]
            self.assertEqual(len(spawns_after_live), 2)

            live_aside = self.app.chat_manager.asides.get(aside_id)
            self.assertIsNotNone(live_aside)
            assert live_aside is not None
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and live_aside._adapter is not None:
                time.sleep(0.02)
            self.assertIsNone(live_aside._adapter)

            st_follow2, _, follow2 = self.request(
                "POST",
                f"/api/sessions/{sid}/asides/{aside_id}/messages",
                body={"text": "Follow-up after reaper"},
            )
            self.assertEqual(st_follow2, 200)
            self.assertEqual(follow2["message"]["content"], "Follow-up after reaper")
            self.drain_until(
                ws_chat,
                lambda msg, _: (
                    msg.get("type") == "aside_status"
                    and msg.get("aside_id") == aside_id
                    and msg.get("status") == "idle"
                ),
                timeout=6.0,
            )

            entries_after_resume = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            all_spawns = [e for e in entries_after_resume if e["kind"] == "spawn"]
            self.assertEqual(len(all_spawns), 3)
            resumed_spawn = all_spawns[2]
            resumed_argv = resumed_spawn["argv"]
            self.assertIn("--resume", resumed_argv)
            self.assertEqual(resumed_argv[resumed_argv.index("--resume") + 1], first_aside_spawn["session_id"])
            self.assertNotIn("--fork-session", resumed_argv)
            self.assertIn("--tools", resumed_argv)
            self.assertEqual(resumed_argv[resumed_argv.index("--tools") + 1], "Read,Glob,Grep")
            self.assertIn("--strict-mcp-config", resumed_argv)
            self.assertNotIn("--mcp-config", resumed_argv)
            self.assertIn("--dangerously-skip-permissions", resumed_argv)
            self.assertIsNone(resumed_spawn["ORCA_LITE_URL"])

            st_del, _, del_resp = self.request("DELETE", f"/api/sessions/{sid}/asides/{aside_id}")
            self.assertEqual(st_del, 200)
            self.assertTrue(del_resp["ok"])
            del_evs = self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "aside_deleted" and msg.get("aside_id") == aside_id,
                timeout=3.0,
            )
            self.assertTrue(any(e.get("anchor_message_id") == asst_msg["id"] for e in del_evs))
            self.assertEqual(self.app.store.list_asides(sid), [])
        finally:
            ws_chat.close()
            ws_events.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_codex_aside_fork_readonly_policy_and_reaper_resume(self) -> None:
        log_file = self.tmp_dir / "codex_aside_log.jsonl"
        _write_aside_mock_codex(self.fake_bin, log_file)
        sid = self._create_chat_session("codex")

        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            snap = ws_chat.recv_json(timeout=3.0)
            self.assertEqual(snap["type"], "snapshot")

            asst_msg = self._run_main_turn(ws_chat, sid, "Inspect app.py")
            self.app.chat_manager.asides.idle_stop_seconds = 0.08

            st_create, _, body = self.request(
                "POST",
                f"/api/sessions/{sid}/asides",
                body={
                    "message_id": asst_msg["id"],
                    "quote": "Inspect app.py",
                    "prompt": "What does line 2 do?",
                },
            )
            self.assertEqual(st_create, 201)
            aside_id = body["aside"]["id"]

            self.drain_until(
                ws_chat,
                lambda msg, _: (
                    msg.get("type") == "aside_status"
                    and msg.get("aside_id") == aside_id
                    and msg.get("status") == "idle"
                ),
                timeout=6.0,
            )

            log_entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            fork_rpc = next(e for e in log_entries if e["kind"] == "rpc" and e["method"] == "thread/fork")
            self.assertEqual(fork_rpc["params"]["threadId"], "thr_main_01")
            self.assertEqual(fork_rpc["params"]["approvalPolicy"], "never")
            self.assertEqual(fork_rpc["params"]["sandbox"], "read-only")

            resume_rpc = next(e for e in log_entries if e["kind"] == "rpc" and e["method"] == "thread/resume")
            self.assertEqual(resume_rpc["params"]["approvalPolicy"], "never")
            self.assertEqual(resume_rpc["params"]["sandbox"], "read-only")
            self.assertNotIn("developerInstructions", resume_rpc["params"])
            self.assertNotIn("config", resume_rpc["params"])

            aside_spawn = next(e for e in log_entries if e["kind"] == "spawn" and e["pid"] == resume_rpc["pid"])
            self.assertIsNone(aside_spawn["ORCA_LITE_URL"])
            self.assertIsNone(aside_spawn["ORCA_LITE_SESSION_ID"])

            live_aside = self.app.chat_manager.asides.get(aside_id)
            assert live_aside is not None
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and live_aside._adapter is not None:
                time.sleep(0.02)
            self.assertIsNone(live_aside._adapter)

            st_follow, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/asides/{aside_id}/messages",
                body={"text": "And line 3?"},
            )
            self.assertEqual(st_follow, 200)
            self.drain_until(
                ws_chat,
                lambda msg, _: (
                    msg.get("type") == "aside_status"
                    and msg.get("aside_id") == aside_id
                    and msg.get("status") == "idle"
                ),
                timeout=6.0,
            )
            entries_after = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            resume_rpcs = [e for e in entries_after if e["kind"] == "rpc" and e["method"] == "thread/resume"]
            self.assertEqual(len(resume_rpcs), 2)
            self.assertEqual(resume_rpcs[0]["params"]["threadId"], resume_rpcs[1]["params"]["threadId"])
            self.assertEqual(resume_rpcs[1]["params"]["approvalPolicy"], "never")
            self.assertEqual(resume_rpcs[1]["params"]["sandbox"], "read-only")

            st_req, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/asides/{aside_id}/messages",
                body={"text": "TRIGGER_USER_INPUT check decline"},
            )
            self.assertEqual(st_req, 200)
            req_evs = self.drain_until(
                ws_chat,
                lambda msg, _: (
                    msg.get("type") == "aside_status"
                    and msg.get("aside_id") == aside_id
                    and msg.get("status") == "idle"
                ),
                timeout=6.0,
            )
            self.assertFalse(
                any(e.get("type") == "aside_status" and e.get("status") == "needs_input" for e in req_evs)
            )
            entries_decline = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            declined = [e for e in entries_decline if e["kind"] == "server_response" and e["id"] == 991]
            self.assertEqual(len(declined), 1)
            self.assertEqual(declined[0]["result"], {"answers": {}})

            self._run_main_turn(ws_chat, sid, "Second Codex turn")
            st_early, _, early_body = self.request(
                "POST",
                f"/api/sessions/{sid}/asides",
                body={
                    "message_id": asst_msg["id"],
                    "quote": "Inspect app.py",
                    "prompt": "Revisit turn one?",
                },
            )
            self.assertEqual(st_early, 201)
            early_id = early_body["aside"]["id"]
            self.assertEqual(early_body["aside"]["anchor_message_id"], asst_msg["id"])
            self.drain_until(
                ws_chat,
                lambda msg, _: (
                    msg.get("type") == "aside_status"
                    and msg.get("aside_id") == early_id
                    and msg.get("status") == "idle"
                ),
                timeout=6.0,
            )
            entries_early = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            fork_rpcs = [e for e in entries_early if e["kind"] == "rpc" and e["method"] == "thread/fork"]
            self.assertEqual(len(fork_rpcs), 2)
            self.assertNotIn("lastTurnId", fork_rpcs[0]["params"])
            self.assertTrue(str(fork_rpcs[1]["params"].get("lastTurnId") or "").endswith("_1"))
            self.assertEqual(fork_rpcs[1]["params"]["approvalPolicy"], "never")
            self.assertEqual(fork_rpcs[1]["params"]["sandbox"], "read-only")
        finally:
            ws_chat.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_rewind_orphan_cleanup_and_main_session_cascade_delete(self) -> None:
        log_file = self.tmp_dir / "claude_rewind_log.jsonl"
        _write_aside_mock_claude(self.fake_bin, log_file)
        sid = self._create_chat_session("claude")

        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws_chat.recv_json(timeout=3.0)

            asst_1 = self._run_main_turn(ws_chat, sid, "First turn")
            st1, _, body1 = self.request(
                "POST",
                f"/api/sessions/{sid}/asides",
                body={"message_id": asst_1["id"], "quote": "First turn", "prompt": "Aside on turn 1"},
            )
            self.assertEqual(st1, 201)
            aside_1_id = body1["aside"]["id"]
            self.drain_until(
                ws_chat,
                lambda msg, _: (
                    msg.get("type") == "aside_status"
                    and msg.get("aside_id") == aside_1_id
                    and msg.get("status") == "idle"
                ),
                timeout=6.0,
            )

            asst_2 = self._run_main_turn(ws_chat, sid, "Second turn")
            st2, _, body2 = self.request(
                "POST",
                f"/api/sessions/{sid}/asides",
                body={"message_id": asst_2["id"], "quote": "Second turn", "prompt": "Aside on turn 2"},
            )
            self.assertEqual(st2, 201)
            aside_2_id = body2["aside"]["id"]
            self.drain_until(
                ws_chat,
                lambda msg, _: (
                    msg.get("type") == "aside_status"
                    and msg.get("aside_id") == aside_2_id
                    and msg.get("status") == "idle"
                ),
                timeout=6.0,
            )

            _, _, state = self.request("GET", f"/api/sessions/{sid}/messages")
            user_msgs = [m for m in state["messages"] if m["role"] == "user"]
            self.assertEqual(len(user_msgs), 2)
            user_2_id = user_msgs[1]["id"]

            st_rw, _, rw_resp = self.request(
                "POST",
                f"/api/sessions/{sid}/rewind",
                body={"message_id": user_2_id},
            )
            self.assertEqual(st_rw, 200)
            self.assertEqual([a["id"] for a in rw_resp["asides"]], [aside_1_id])
            self.assertIsNone(self.app.store.get_session(aside_2_id))
            self.assertEqual(self.app.store.list_chat_messages(aside_2_id), [])
            self.assertIsNone(self.app.chat_manager.asides.get(aside_2_id))
            self.assertIsNotNone(self.app.store.get_session(aside_1_id))

            st_del, _, _ = self.request("DELETE", f"/api/sessions/{sid}")
            self.assertEqual(st_del, 200)
            self.assertIsNone(self.app.store.get_session(aside_1_id))
            self.assertEqual(self.app.store.list_chat_messages(aside_1_id), [])
            self.assertIsNone(self.app.chat_manager.asides.get(aside_1_id))
        finally:
            ws_chat.close()

    def test_aside_validation_errors_cross_session_and_rollback(self) -> None:
        log_file = self.tmp_dir / "claude_val_log.jsonl"
        _write_aside_mock_claude(self.fake_bin, log_file)
        sid_a = self._create_chat_session("claude")
        sid_b = self._create_chat_session("claude")

        ws_a = RawWSClient(self.host, self.port, f"/ws/chat/{sid_a}?token={self.auth_token}")
        try:
            ws_a.recv_json(timeout=3.0)

            st_no_turn, _, err_no_turn = self.request(
                "POST",
                f"/api/sessions/{sid_a}/asides",
                body={"message_id": "msg_missing", "quote": "hello", "prompt": "explain"},
            )
            self.assertEqual(st_no_turn, 400)
            self.assertIn("completed turn", err_no_turn["error"].lower())

            asst_1 = self._run_main_turn(ws_a, sid_a, "Turn one")
            asst_2 = self._run_main_turn(ws_a, sid_a, "Turn two")

            st_old, _, old_body = self.request(
                "POST",
                f"/api/sessions/{sid_a}/asides",
                body={"message_id": asst_1["id"], "quote": "Turn one", "prompt": "Why turn one?"},
            )
            self.assertEqual(st_old, 201)
            old_aside_id = old_body["aside"]["id"]
            self.assertEqual(old_body["aside"]["anchor_message_id"], asst_1["id"])
            self.drain_until(
                ws_a,
                lambda msg, _: (
                    msg.get("type") == "aside_status"
                    and msg.get("aside_id") == old_aside_id
                    and msg.get("status") == "idle"
                ),
                timeout=6.0,
            )
            val_entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            early_spawns = [e for e in val_entries if e["kind"] == "spawn" and "--fork-session" in e["argv"]]
            self.assertTrue(early_spawns)
            early_argv = early_spawns[-1]["argv"]
            self.assertIn("--resume-session-at", early_argv)
            self.assertEqual(
                early_argv[early_argv.index("--resume-session-at") + 1],
                "uuid_claude_main_01_1",
            )

            self._run_main_turn(ws_a, sid_a, "Turn three to rewind")
            user_msgs_rw = [m for m in self.app.store.list_chat_messages(sid_a) if m.role == "user"]
            st_rw, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid_a}/rewind",
                body={"message_id": user_msgs_rw[-1].id},
            )
            self.assertEqual(st_rw, 200)
            self.app.store.update_chat_message(asst_1["id"], metadata={})
            st_rw_early, _, rw_early_body = self.request(
                "POST",
                f"/api/sessions/{sid_a}/asides",
                body={"message_id": asst_1["id"], "quote": "Turn one", "prompt": "After rewind without uuid?"},
            )
            self.assertEqual(st_rw_early, 201)
            rw_early_id = rw_early_body["aside"]["id"]
            self.drain_until(
                ws_a,
                lambda msg, _: (
                    msg.get("type") == "aside_status"
                    and msg.get("aside_id") == rw_early_id
                    and msg.get("status") == "idle"
                ),
                timeout=6.0,
            )
            rw_entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            rw_spawns = [e for e in rw_entries if e["kind"] == "spawn" and "--fork-session" in e["argv"]]
            rw_argv = rw_spawns[-1]["argv"]
            self.assertIn("--resume-session-at", rw_argv)
            self.assertEqual(
                rw_argv[rw_argv.index("--resume-session-at") + 1],
                "uuid_claude_main_01_2",
            )

            user_msgs = [m for m in self.app.store.list_chat_messages(sid_a) if m.role == "user"]
            st_user, _, err_user = self.request(
                "POST",
                f"/api/sessions/{sid_a}/asides",
                body={"message_id": user_msgs[0].id, "quote": "Turn one", "prompt": "Why?"},
            )
            self.assertEqual(st_user, 400)
            self.assertIn("completed assistant response", err_user["error"].lower())

            st_missing, _, err_missing = self.request(
                "POST",
                f"/api/sessions/{sid_a}/asides",
                body={"message_id": "msg_nonexistent", "quote": "Turn one", "prompt": "Why?"},
            )
            self.assertEqual(st_missing, 400)
            self.assertIn("completed assistant response", err_missing["error"].lower())

            for bad_body in (
                {"message_id": asst_2["id"], "quote": "   ", "prompt": "Why?"},
                {"message_id": asst_2["id"], "quote": "x" * 2001, "prompt": "Why?"},
                {"message_id": asst_2["id"], "quote": "bad\x00quote", "prompt": "Why?"},
                {"message_id": asst_2["id"], "quote": "Turn two", "prompt": "   "},
                {"message_id": asst_2["id"], "quote": "Turn two", "prompt": "bad\x00prompt"},
            ):
                st_bad, _, _ = self.request("POST", f"/api/sessions/{sid_a}/asides", body=bad_body)
                self.assertEqual(st_bad, 400)

            st_ok, _, ok_body = self.request(
                "POST",
                f"/api/sessions/{sid_a}/asides",
                body={"message_id": asst_2["id"], "quote": "Turn two", "prompt": "Check this"},
            )
            self.assertEqual(st_ok, 201)
            aside_id = ok_body["aside"]["id"]
            self.drain_until(
                ws_a,
                lambda msg, _: (
                    msg.get("type") == "aside_status"
                    and msg.get("aside_id") == aside_id
                    and msg.get("status") == "idle"
                ),
                timeout=6.0,
            )

            st_xmsg, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid_b}/asides/{aside_id}/messages",
                body={"text": "Cross session"},
            )
            self.assertEqual(st_xmsg, 404)
            st_xdel, _, _ = self.request("DELETE", f"/api/sessions/{sid_b}/asides/{aside_id}")
            self.assertEqual(st_xdel, 404)

            st_send_hold, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid_a}/messages",
                body={"text": "HOLD_TURN stay busy"},
            )
            self.assertEqual(st_send_hold, 202)
            self.drain_until(
                ws_a,
                lambda msg, _: msg.get("type") == "message_delta" and "Holding..." in msg.get("delta", ""),
                timeout=5.0,
            )
            st_busy, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid_a}/asides",
                body={"message_id": asst_2["id"], "quote": "Turn two", "prompt": "While busy"},
            )
            self.assertEqual(st_busy, 409)

            self.request("POST", f"/api/sessions/{sid_a}/interrupt")
            self.drain_until(
                ws_a,
                lambda msg, _: msg.get("type") == "status" and msg.get("status") == "idle",
                timeout=5.0,
            )

            asst_3 = self._run_main_turn(ws_a, sid_a, "Turn three before failure")
            st_busy_aside_create, _, busy_aside_body = self.request(
                "POST",
                f"/api/sessions/{sid_a}/asides",
                body={"message_id": asst_3["id"], "quote": "Turn three", "prompt": "HOLD_TURN stay busy"},
            )
            self.assertEqual(st_busy_aside_create, 201)
            busy_aside_id = busy_aside_body["aside"]["id"]
            self.drain_until(
                ws_a,
                lambda msg, _: (
                    msg.get("type") == "aside_delta"
                    and msg.get("aside_id") == busy_aside_id
                    and "Holding..." in msg.get("delta", "")
                ),
                timeout=5.0,
            )
            st_aside_conflict, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid_a}/asides/{busy_aside_id}/messages",
                body={"text": "Concurrent follow-up"},
            )
            self.assertEqual(st_aside_conflict, 409)
            self.request("DELETE", f"/api/sessions/{sid_a}/asides/{busy_aside_id}")
            self.drain_until(
                ws_a,
                lambda msg, _: msg.get("type") == "aside_deleted" and msg.get("aside_id") == busy_aside_id,
                timeout=3.0,
            )

            claude_bin = self.fake_bin / "claude"
            if claude_bin.exists() or claude_bin.is_symlink():
                claude_bin.unlink()
            claude_bin.write_text("#!/nonexistent_interpreter_orca_aside_test\n", encoding="utf-8")
            os.chmod(claude_bin, 0o755)
            before_count = len(self.app.store.list_asides(sid_a))
            st_fail, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid_a}/asides",
                body={"message_id": asst_3["id"], "quote": "Turn three", "prompt": "Should fail"},
            )
            self.assertEqual(st_fail, 400)
            self.assertEqual(len(self.app.store.list_asides(sid_a)), before_count)
            rollback_evs = self.drain_until(
                ws_a,
                lambda msg, _: msg.get("type") == "aside_deleted",
                timeout=3.0,
            )
            self.assertTrue(any(e.get("type") == "aside_deleted" for e in rollback_evs))
        finally:
            ws_a.close()
            self.request("DELETE", f"/api/sessions/{sid_a}")
            self.request("DELETE", f"/api/sessions/{sid_b}")

    def test_store_legacy_migration_adds_aside_columns(self) -> None:
        legacy_db = self.tmp_dir / "legacy_aside_v1.db"
        create_legacy_v1_db(legacy_db)
        store = Store(str(legacy_db))
        try:
            conn = sqlite3.connect(str(legacy_db))
            try:
                cols = {row[1] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()}
            finally:
                conn.close()
            self.assertIn("aside_anchor_session_id", cols)
            self.assertIn("aside_anchor_message_id", cols)
            self.assertIn("aside_quote", cols)
            self.assertEqual(store.list_sessions(), [])
            self.assertEqual(store.list_asides("missing"), [])
        finally:
            store.close()

    def test_aside_anchor_eligibility_ignores_subagent_and_whitespace(self) -> None:
        log_file = self.tmp_dir / "claude_anchor_log.jsonl"
        _write_aside_mock_claude(self.fake_bin, log_file)
        sid = self._create_chat_session("claude")

        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws_chat.recv_json(timeout=3.0)
            asst_msg = self._run_main_turn(ws_chat, sid, "Explain cache invalidation")

            sub_msg = self.app.store.append_chat_message(
                session_id=sid,
                role="assistant",
                kind="text",
                content="Subagent child output",
                metadata={"parent_tool_use_id": "toolu_child_1"},
                status="done",
            )
            ws_msg = self.app.store.append_chat_message(
                session_id=sid,
                role="assistant",
                kind="text",
                content="   \n\t  ",
                status="done",
            )

            st_sub, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/asides",
                body={"message_id": sub_msg.id, "quote": "Subagent", "prompt": "Should reject"},
            )
            self.assertEqual(st_sub, 400)
            st_ws, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/asides",
                body={"message_id": ws_msg.id, "quote": "blank", "prompt": "Should reject"},
            )
            self.assertEqual(st_ws, 400)

            st_ok, _, body = self.request(
                "POST",
                f"/api/sessions/{sid}/asides",
                body={"message_id": asst_msg["id"], "quote": "cache invalidation", "prompt": "Why?"},
            )
            self.assertEqual(st_ok, 201)
            aside_id = body["aside"]["id"]
            self.drain_until(
                ws_chat,
                lambda msg, _: (
                    msg.get("type") == "aside_status"
                    and msg.get("aside_id") == aside_id
                    and msg.get("status") == "idle"
                ),
                timeout=6.0,
            )
        finally:
            ws_chat.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_aside_failed_followup_after_reaper_emits_aside_sync(self) -> None:
        log_file = self.tmp_dir / "claude_sync_log.jsonl"
        _write_aside_mock_claude(self.fake_bin, log_file)
        sid = self._create_chat_session("claude")

        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws_chat.recv_json(timeout=3.0)
            asst_msg = self._run_main_turn(ws_chat, sid, "Explain locks")
            self.app.chat_manager.asides.idle_stop_seconds = 0.05

            st_create, _, body = self.request(
                "POST",
                f"/api/sessions/{sid}/asides",
                body={"message_id": asst_msg["id"], "quote": "locks", "prompt": "Which lock?"},
            )
            self.assertEqual(st_create, 201)
            aside_id = body["aside"]["id"]
            self.drain_until(
                ws_chat,
                lambda msg, _: (
                    msg.get("type") == "aside_status"
                    and msg.get("aside_id") == aside_id
                    and msg.get("status") == "idle"
                ),
                timeout=6.0,
            )

            live_aside = self.app.chat_manager.asides.get(aside_id)
            assert live_aside is not None
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and live_aside._adapter is not None:
                time.sleep(0.02)
            self.assertIsNone(live_aside._adapter)

            claude_bin = self.fake_bin / "claude"
            if claude_bin.exists() or claude_bin.is_symlink():
                claude_bin.unlink()
            claude_bin.write_text("#!/nonexistent_interpreter_orca_aside_sync\n", encoding="utf-8")
            os.chmod(claude_bin, 0o755)

            st_fail, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/asides/{aside_id}/messages",
                body={"text": "Rolled back follow-up"},
            )
            self.assertEqual(st_fail, 400)
            sync_evs = self.drain_until(
                ws_chat,
                lambda msg, _: msg.get("type") == "aside_sync" and msg.get("aside_id") == aside_id,
                timeout=3.0,
            )
            sync_ev = next(e for e in sync_evs if e.get("type") == "aside_sync" and e.get("aside_id") == aside_id)
            self.assertEqual(sync_ev["status"], "idle")
            self.assertFalse(any(m.get("content") == "Rolled back follow-up" for m in sync_ev["messages"]))
            self.assertTrue(any(m.get("content") == "Which lock?" for m in sync_ev["messages"]))
        finally:
            ws_chat.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_aside_concurrency_delete_session_and_delete_aside_races(self) -> None:
        log_file = self.tmp_dir / "claude_race_log.jsonl"
        _write_aside_mock_claude(self.fake_bin, log_file)

        sid_a = self._create_chat_session("claude")
        ws_a = RawWSClient(self.host, self.port, f"/ws/chat/{sid_a}?token={self.auth_token}")
        orig_build = self.app.chat_manager.build_aside_session
        try:
            ws_a.recv_json(timeout=3.0)
            asst_a = self._run_main_turn(ws_a, sid_a, "Race session delete")

            entered_build = threading.Event()
            release_build = threading.Event()

            def _slow_build(*args: Any, **kwargs: Any) -> Any:
                entered_build.set()
                release_build.wait(timeout=3.0)
                return orig_build(*args, **kwargs)

            setattr(self.app.chat_manager, "build_aside_session", _slow_build)
            create_res: Dict[str, Any] = {}
            delete_res: Dict[str, Any] = {}

            def _do_create() -> None:
                st, _, body = self.request(
                    "POST",
                    f"/api/sessions/{sid_a}/asides",
                    body={"message_id": asst_a["id"], "quote": "Race", "prompt": "Concurrent create"},
                )
                create_res["status"] = st
                create_res["body"] = body

            def _do_delete() -> None:
                st, _, body = self.request("DELETE", f"/api/sessions/{sid_a}")
                delete_res["status"] = st
                delete_res["body"] = body

            t_create = threading.Thread(target=_do_create)
            t_create.start()
            self.assertTrue(entered_build.wait(timeout=3.0))

            t_delete = threading.Thread(target=_do_delete)
            t_delete.start()
            time.sleep(0.05)
            release_build.set()

            t_create.join(timeout=5.0)
            t_delete.join(timeout=5.0)
            self.assertEqual(delete_res.get("status"), 200)
            self.assertIn(create_res.get("status"), (404, 409))
            self.assertEqual(len(self.app.chat_manager.asides._sessions), 0)
            self.assertEqual(self.app.store.list_asides(sid_a), [])
        finally:
            setattr(self.app.chat_manager, "build_aside_session", orig_build)
            ws_a.close()

        sid_b = self._create_chat_session("claude")
        ws_b = RawWSClient(self.host, self.port, f"/ws/chat/{sid_b}?token={self.auth_token}")
        try:
            ws_b.recv_json(timeout=3.0)
            asst_b = self._run_main_turn(ws_b, sid_b, "Race aside delete")
            st_c, _, body_c = self.request(
                "POST",
                f"/api/sessions/{sid_b}/asides",
                body={"message_id": asst_b["id"], "quote": "aside delete", "prompt": "Initial"},
            )
            self.assertEqual(st_c, 201)
            aside_id = body_c["aside"]["id"]
            self.drain_until(
                ws_b,
                lambda msg, _: (
                    msg.get("type") == "aside_status"
                    and msg.get("aside_id") == aside_id
                    and msg.get("status") == "idle"
                ),
                timeout=6.0,
            )

            live_aside = self.app.chat_manager.asides.get(aside_id)
            assert live_aside is not None
            orig_send = live_aside.send_user_message
            entered_send = threading.Event()
            release_send = threading.Event()

            def _paused_send(*args: Any, **kwargs: Any) -> Any:
                entered_send.set()
                release_send.wait(timeout=3.0)
                return orig_send(*args, **kwargs)

            setattr(live_aside, "send_user_message", _paused_send)
            send_res: Dict[str, Any] = {}

            def _do_send() -> None:
                st, _, body = self.request(
                    "POST",
                    f"/api/sessions/{sid_b}/asides/{aside_id}/messages",
                    body={"text": "Concurrent follow-up during delete"},
                )
                send_res["status"] = st
                send_res["body"] = body

            t_send = threading.Thread(target=_do_send)
            t_send.start()
            self.assertTrue(entered_send.wait(timeout=3.0))

            st_del, _, _ = self.request("DELETE", f"/api/sessions/{sid_b}/asides/{aside_id}")
            self.assertEqual(st_del, 200)
            release_send.set()
            t_send.join(timeout=5.0)

            self.assertEqual(send_res.get("status"), 404)
            self.assertIsNone(self.app.chat_manager.asides.get(aside_id))
            self.assertEqual(len(self.app.chat_manager.asides._sessions), 0)

            st_c2, _, body_c2 = self.request(
                "POST",
                f"/api/sessions/{sid_b}/asides",
                body={"message_id": asst_b["id"], "quote": "aside delete", "prompt": "Second"},
            )
            self.assertEqual(st_c2, 201)
            aside_id_2 = body_c2["aside"]["id"]
            self.drain_until(
                ws_b,
                lambda msg, _: (
                    msg.get("type") == "aside_status"
                    and msg.get("aside_id") == aside_id_2
                    and msg.get("status") == "idle"
                ),
                timeout=6.0,
            )
            live_aside_2 = self.app.chat_manager.asides.get(aside_id_2)
            assert live_aside_2 is not None
            orig_send_2 = live_aside_2.send_user_message

            def _delete_row_then_send(*args: Any, **kwargs: Any) -> Any:
                self.app.store.delete_session(aside_id_2)
                return orig_send_2(*args, **kwargs)

            setattr(live_aside_2, "send_user_message", _delete_row_then_send)
            st_fk, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid_b}/asides/{aside_id_2}/messages",
                body={"text": "Hits FK after concurrent DB delete"},
            )
            self.assertEqual(st_fk, 404)
            self.assertIsNone(self.app.chat_manager.asides.get(aside_id_2))
            self.assertEqual(len(self.app.chat_manager.asides._sessions), 0)
        finally:
            ws_b.close()
            self.request("DELETE", f"/api/sessions/{sid_b}")


if __name__ == "__main__":
    unittest.main()
