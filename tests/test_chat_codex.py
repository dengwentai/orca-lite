from __future__ import annotations

import base64
import json
import os
import unittest

from orca_lite.chat.codex_adapter import CodexAppServerAdapter
from orca_lite.chat.codex_exec import CodexExecAdapter
from orca_lite.models import PermissionMode

from tests.fake_clis import (
    create_mock_claude,
    create_mock_codex_app_server,
    create_mock_codex_exec_only,
    write_codex_script,
)
from tests.helpers import ChatTestBase, RawWSClient, SAMPLE_PNG


class TestCodexChat(ChatTestBase):
    def test_codex_app_server_streaming_approval_and_interrupt(self) -> None:
        log_file = self.tmp_dir / "codex_log.jsonl"
        create_mock_claude(self.fake_bin, self.tmp_dir / "unused_claude_log.jsonl")
        create_mock_codex_app_server(self.fake_bin, log_file)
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
        create_mock_codex_exec_only(self.fake_bin, log_file)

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

    def test_codex_app_server_ignores_user_message_passes_resume_policy_and_safe_interrupt(self) -> None:
        log_file = self.tmp_dir / "codex_audit_log.jsonl"
        write_codex_script(
            self.fake_bin,
            """
            thread_id = "thr_resumed_42"
            turn_counter = 0

            for msg in iter_stdin():
                record(msg)
                method = msg.get("method")
                rpc_id = msg.get("id")
                params = msg.get("params") or {}
                if method == "initialize":
                    rpc_ok(rpc_id, {"serverInfo": {"name": "codex"}})
                elif method == "initialized":
                    continue
                elif method == "thread/resume":
                    thread_id = params.get("threadId") or thread_id
                    rpc_ok(rpc_id, {"thread": {"id": thread_id, "model": "gpt-5.4"}})
                elif method == "turn/interrupt":
                    rpc_err(rpc_id, -32000, "Turn already completed")
                elif method == "turn/start":
                    turn_counter += 1
                    turn_id = f"turn_{turn_counter}"
                    utext = prompt_text(params)
                    rpc_ok(rpc_id, {"turn": {"id": turn_id}})
                    rpc_ev("turn/started", {"turn": {"id": turn_id}})
                    rpc_ev("item/started", {"item": {"id": "u1", "type": "userMessage", "text": utext}})
                    rpc_ev("item/completed", {"item": {"id": "u1", "type": "userMessage", "text": utext}})
                    rpc_ev("item/started", {"item": {"id": "a1", "type": "agentMessage"}})
                    rpc_ev("item/completed", {"item": {"id": "a1", "type": "agentMessage", "text": "Reply: " + utext}})
                    rpc_ev("turn/completed", {"turn": {"id": turn_id, "status": "completed"}})
            """,
            version="codex-cli 0.172.0",
            log_file=log_file,
            require_app_server=True,
        )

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
        write_codex_script(
            self.fake_bin,
            """
            record({"argv": args})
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
                    {"type": "thread.started", "thread_id": "thr_exec_128k"},
                    {"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "Drained: " + prompt}},
                    {"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 5}},
                ):
                    emit(ev)
                sys.exit(0)
            sys.exit(1)
            """,
            version="codex-cli 0.140.0",
            log_file=log_file,
            extra_imports="time",
            app_server_help=False,
        )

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
            self.assertNotIn("--sandbox", resume_call)
            self.assertIn("-c", resume_call)
            self.assertIn('sandbox_mode="read-only"', resume_call)

            live = self.app.chat_manager.get(sid)
            assert live is not None
            live.update_record_fields(permission_mode=PermissionMode.FULL.value)
            exec_adapter = CodexExecAdapter(live)
            full_resume_argv = exec_adapter._build_argv()
            self.assertIn("--dangerously-bypass-approvals-and-sandbox", full_resume_argv)
        finally:
            ws_chat.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_codex_app_server_steer_and_rewind_via_http_and_ws(self) -> None:
        log_file = self.tmp_dir / "codex_v3_log.jsonl"
        create_mock_codex_app_server(self.fake_bin, log_file)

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

    def test_failed_steer_leaves_no_phantom_message_and_codex_mid_rewind_fidelity(self) -> None:
        log_file = self.tmp_dir / "codex_fail_log.jsonl"
        write_codex_script(
            self.fake_bin,
            """
            thread_id = "thr_fail_test_1"
            turn_counter = 0
            for msg in iter_stdin():
                record(msg)
                method = msg.get("method")
                rpc_id = msg.get("id")
                params = msg.get("params") or {}
                if method == "initialize":
                    rpc_ok(rpc_id, {"serverInfo": {"name": "codex"}})
                elif method == "initialized":
                    continue
                elif method == "thread/start":
                    rpc_ok(rpc_id, {"thread": {"id": thread_id, "model": "gpt-5.4"}})
                elif method == "thread/resume":
                    if params.get("threadId") == "thr_resume_fail":
                        rpc_err(rpc_id, -32001, "Thread not found")
                    else:
                        thread_id = params.get("threadId") or thread_id
                        rpc_ok(rpc_id, {"thread": {"id": thread_id, "model": "gpt-5.4"}})
                elif method == "turn/start":
                    turn_counter += 1
                    turn_id = f"turn_{turn_counter}"
                    utext = prompt_text(params)
                    rpc_ok(rpc_id, {"turn": {"id": turn_id}})
                    rpc_ev("turn/started", {"turn": {"id": turn_id}})
                    if "STEER_FAIL" in utext:
                        rpc_ev("item/started", {"item": {"id": "it_sf", "type": "agentMessage"}})
                        rpc_ev("item/agentMessage/delta", {"itemId": "it_sf", "delta": "Busy working..."})
                        for next_msg in iter_stdin():
                            record(next_msg)
                            if next_msg.get("method") == "turn/steer":
                                rpc_err(next_msg.get("id"), -32000, "Turn already finishing")
                            elif next_msg.get("method") == "turn/interrupt":
                                rpc_ok(next_msg.get("id"), {"ok": True})
                                rpc_ev("item/completed", {"item": {"id": "it_sf", "type": "agentMessage", "text": "Busy working..."}})
                                rpc_ev("turn/completed", {"turn": {"id": turn_id, "status": "interrupted"}})
                                break
                    else:
                        rpc_ev("item/completed", {"item": {"id": f"it_{turn_counter}", "type": "agentMessage", "text": "Done"}})
                        rpc_ev("turn/completed", {"turn": {"id": turn_id, "status": "completed"}})
            """,
            version="codex-cli 0.172.0",
            log_file=log_file,
            require_app_server=True,
        )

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

    def test_codex_app_server_and_exec_image_attachments(self) -> None:
        log_file = self.tmp_dir / "codex_img_log.jsonl"
        create_mock_codex_app_server(self.fake_bin, log_file)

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
            png_b64 = base64.b64encode(SAMPLE_PNG).decode("ascii")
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

    def test_codex_protocol_user_input_telemetry_plan_streaming_diff_and_notices(self) -> None:
        log_file = self.tmp_dir / "codex_v5_log.jsonl"
        write_codex_script(
            self.fake_bin,
            """
            for msg in iter_stdin():
                record({"kind": "rpc", "msg": msg})
                method = msg.get("method")
                rpc_id = msg.get("id")
                if method == "initialize":
                    rpc_ok(rpc_id, {"serverInfo": {"name": "codex"}})
                elif method == "thread/start":
                    rpc_ok(rpc_id, {"thread": {"id": "thr_v5_1", "model": "gpt-5.4"}})
                elif method == "turn/start":
                    rpc_ok(rpc_id, {"turn": {"id": "turn_v5_1"}})
                    rpc_ev("turn/started", {"threadId": "thr_v5_1", "turn": {"id": "turn_v5_1"}})
                    rpc_ev(
                        "turn/plan/updated",
                        {
                            "threadId": "thr_v5_1",
                            "explanation": "Executing migration",
                            "plan": [
                                {"step": "Check schema", "status": "completed"},
                                {"step": "Run tests", "status": "inProgress"},
                            ],
                        },
                    )
                    rpc_ev("item/started", {"threadId": "thr_v5_1", "item": {"id": "it_plan_1", "type": "plan"}})
                    rpc_ev("item/plan/delta", {"threadId": "thr_v5_1", "itemId": "it_plan_1", "delta": "Step A\\n"})
                    rpc_ev("item/completed", {"threadId": "thr_v5_1", "item": {"id": "it_plan_1", "type": "plan", "text": "Step A\\nStep B"}})

                    emit({
                        "jsonrpc": "2.0",
                        "id": 91,
                        "method": "item/tool/requestUserInput",
                        "params": {
                            "questions": [
                                {
                                    "id": "env",
                                    "header": "Target",
                                    "question": "Which env?",
                                    "isOther": True,
                                    "isSecret": False,
                                    "options": [{"label": "dev", "description": "Dev env"}],
                                }
                            ]
                        },
                    })
                    for reply in iter_stdin():
                        record({"kind": "reply", "msg": reply})
                        if reply.get("id") == 91:
                            break

                    rpc_ev("item/started", {"threadId": "thr_v5_1", "item": {"id": "it_cmd_1", "type": "commandExecution", "command": "echo hi"}})
                    rpc_ev("item/commandExecution/outputDelta", {"threadId": "thr_v5_1", "itemId": "it_cmd_1", "delta": "line1\\n"})
                    rpc_ev("item/commandExecution/outputDelta", {"threadId": "thr_v5_1", "itemId": "it_cmd_1", "delta": "line2\\n"})
                    rpc_ev(
                        "item/completed",
                        {
                            "threadId": "thr_v5_1",
                            "item": {
                                "id": "it_cmd_1",
                                "type": "commandExecution",
                                "command": "echo hi",
                                "aggregatedOutput": "line1\\nline2\\n",
                                "exitCode": 0,
                                "status": "completed",
                            },
                        },
                    )
                    rpc_ev(
                        "item/completed",
                        {
                            "threadId": "thr_v5_1",
                            "item": {
                                "id": "it_fc_1",
                                "type": "fileChange",
                                "changes": [
                                    {
                                        "path": "a.py",
                                        "diff": "--- a/a.py\\n+++ b/a.py\\n@@ -1,2 +1,3 @@\\n keep\\n-old\\n+new1\\n+new2",
                                    }
                                ],
                                "status": "completed",
                            },
                        },
                    )
                    rpc_ev(
                        "item/completed",
                        {
                            "threadId": "thr_v5_1",
                            "item": {
                                "id": "it_ws_1",
                                "type": "webSearch",
                                "query": "python difflib",
                                "results": [{"title": "Python Docs", "url": "https://docs.python.org"}],
                            },
                        },
                    )
                    rpc_ev(
                        "item/completed",
                        {
                            "threadId": "thr_v5_1",
                            "item": {
                                "id": "it_mcp_1",
                                "type": "mcpToolCall",
                                "server": "db",
                                "tool": "query",
                                "arguments": {"sql": "SELECT 1"},
                                "error": {"message": "tool boom"},
                            },
                        },
                    )
                    rpc_ev("error", {"willRetry": True, "message": "temporary 503"})
                    rpc_ev("thread/compacted", {"threadId": "thr_v5_1"})
                    rpc_ev(
                        "thread/tokenUsage/updated",
                        {
                            "threadId": "thr_v5_1",
                            "tokenUsage": {
                                "last": {"totalTokens": 50000, "inputTokens": 40000, "outputTokens": 10000},
                                "modelContextWindow": 200000,
                            },
                        },
                    )
                    time.sleep(0.02)
                    rpc_ev("turn/completed", {"threadId": "thr_v5_1", "turn": {"id": "turn_v5_1", "status": "interrupted"}})
            """,
            log_file=log_file,
            extra_imports="time",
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

    def test_codex_v2_subagent_activity_wait_separation_and_child_isolation(self) -> None:
        write_codex_script(
            self.fake_bin,
            """
            for msg in iter_stdin():
                method = msg.get("method")
                rpc_id = msg.get("id")
                params = msg.get("params") or {}
                if method == "initialize":
                    rpc_ok(rpc_id, {"serverInfo": {"name": "codex"}})
                elif method == "thread/start":
                    rpc_ok(rpc_id, {"thread": {"id": "thr_main_v2", "model": "gpt-5.4"}})
                elif method == "turn/start":
                    utext = prompt_text(params)
                    if "START_SUBAGENTS" in utext:
                        rpc_ok(rpc_id, {"turn": {"id": "turn_v2_1"}})
                        evts = [
                            ("turn/started", {"threadId": "thr_main_v2", "turn": {"id": "turn_v2_1"}}),
                            ("item/started", {"threadId": "thr_main_v2", "item": {"id": "rs_v2_1", "type": "reasoning", "summary": []}}),
                            ("item/reasoning/summaryTextDelta", {"threadId": "thr_main_v2", "itemId": "rs_v2_1", "delta": "**Planning subagent work**\\nSpawning explorer..."}),
                            ("item/completed", {"threadId": "thr_main_v2", "item": {"id": "rs_v2_1", "type": "reasoning", "summary": [{"text": "**Planning subagent work**\\nSpawning explorer..."}]}}),
                            ("item/completed", {"threadId": "thr_main_v2", "item": {"id": "sa_start_1", "type": "subAgentActivity", "kind": "started", "agentThreadId": "thr_child_1", "agentPath": "/root/explorer", "model": "gpt-5.4", "reasoningEffort": "high"}}),
                            ("item/completed", {"threadId": "thr_main_v2", "item": {"id": "sa_root_1", "type": "subAgentActivity", "kind": "interacted", "agentThreadId": "thr_main_v2", "agentPath": "/root"}}),
                            ("thread/started", {"thread": {"id": "thr_child_2", "model": "gpt-5.4", "source": {"subAgent": {"thread_spawn": {"agent_path": "/root/tester", "agent_nickname": "Tester"}}}}}),
                            ("item/started", {"threadId": "thr_child_1", "item": {"id": "child_cmd_1", "type": "commandExecution", "command": ["git", "status"], "exitCode": None}}),
                            ("item/completed", {"threadId": "thr_child_1", "item": {"id": "child_cmd_1", "type": "commandExecution", "command": ["git", "status"], "exitCode": 0, "aggregatedOutput": "clean"}}),
                            ("item/started", {"threadId": "thr_child_1", "item": {"id": "child_stream_1", "type": "agentMessage"}}),
                            ("item/agentMessage/delta", {"threadId": "thr_child_1", "itemId": "child_stream_1", "delta": "Working on audit..."}),
                            ("item/started", {"threadId": "thr_main_v2", "item": {"id": "call_wait_1", "type": "collabAgentToolCall", "tool": "wait", "receiverThreadIds": ["thr_child_1"], "status": "inProgress"}}),
                            ("item/completed", {"threadId": "thr_main_v2", "item": {"id": "call_wait_1", "type": "collabAgentToolCall", "tool": "wait", "receiverThreadIds": ["thr_child_1"], "agentsStates": {}, "status": "completed"}}),
                            ("turn/completed", {"threadId": "thr_main_v2", "turn": {"id": "turn_v2_1", "status": "completed"}}),
                        ]
                        for m_name, p_obj in evts:
                            rpc_ev(m_name, p_obj)
                    else:
                        rpc_ok(rpc_id, {"turn": {"id": "turn_v2_2"}})
                        evts = [
                            ("turn/started", {"threadId": "thr_main_v2", "turn": {"id": "turn_v2_2"}}),
                            ("item/completed", {"threadId": "thr_child_1", "item": {"id": "child_stream_1", "type": "agentMessage", "text": "Audit complete: 0 bugs."}}),
                            ("turn/completed", {"threadId": "thr_child_1", "turn": {"id": "turn_c1", "status": "completed"}}),
                            ("item/completed", {"threadId": "thr_main_v2", "item": {"id": "subagent-completed-1", "type": "subAgentActivity", "kind": "completed", "agentThreadId": "thr_child_1", "agentPath": "/root/explorer"}}),
                            ("thread/closed", {"threadId": "thr_child_2"}),
                            ("turn/completed", {"threadId": "thr_main_v2", "turn": {"id": "turn_v2_2", "status": "completed"}}),
                        ]
                        for m_name, p_obj in evts:
                            rpc_ev(m_name, p_obj)
            """,
            version="codex-cli 0.190.0",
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

    def test_send_ordering_colon_parent_item_finalization_and_output_guard(self) -> None:
        write_codex_script(
            self.fake_bin,
            """
            for msg in iter_stdin():
                method = msg.get("method")
                rpc_id = msg.get("id")
                if method == "initialize":
                    rpc_ok(rpc_id, {"serverInfo": {"name": "codex"}})
                elif method == "initialized":
                    continue
                elif method == "thread/start":
                    rpc_ok(rpc_id, {"thread": {"id": "thr_order_1", "model": "gpt-5.4"}})
                elif method == "turn/start":
                    rpc_ev("turn/started", {"threadId": "thr_order_1", "turn": {"id": "turn_ord_1"}})
                    rpc_ev("item/started", {"threadId": "thr_order_1", "item": {"id": "ns:parent_stream_1", "type": "agentMessage"}})
                    rpc_ev("item/agentMessage/delta", {"threadId": "thr_order_1", "itemId": "ns:parent_stream_1", "delta": "Fast assistant reply"})
                    rpc_ev("item/started", {"threadId": "thr_order_1", "item": {"id": "cmd_keep_out", "type": "commandExecution", "command": "echo hi"}})
                    rpc_ev("item/commandExecution/outputDelta", {"threadId": "thr_order_1", "itemId": "cmd_keep_out", "delta": "streamed line"})
                    rpc_ev("item/completed", {"threadId": "thr_order_1", "item": {"id": "cmd_keep_out", "type": "commandExecution", "command": "echo hi", "aggregatedOutput": "", "exitCode": 0}})
                    rpc_ev("item/started", {"threadId": "thr_order_1", "item": {"id": "cmd_clear_trunc", "type": "commandExecution", "command": "seq 10"}})
                    rpc_ev("item/commandExecution/outputDelta", {"threadId": "thr_order_1", "itemId": "cmd_clear_trunc", "delta": "x" * 150000})
                    rpc_ev("item/completed", {"threadId": "thr_order_1", "item": {"id": "cmd_clear_trunc", "type": "commandExecution", "command": "seq 10", "aggregatedOutput": "short final", "exitCode": 0}})
                    rpc_ok(rpc_id, {"turn": {"id": "turn_ord_1"}})
                    rpc_ev("turn/completed", {"threadId": "thr_order_1", "turn": {"id": "turn_ord_1", "status": "completed"}})
            """,
            version="codex-cli 0.175.0",
            require_app_server=True,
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
        write_codex_script(
            self.fake_bin,
            """
            if args == ["app-server", "--help"] or args == ["app-server"]:
                sys.exit(1)
            prompt = sys.stdin.read().strip()
            emit({"type": "thread.started", "thread_id": "thr_exec_hard"})
            if "HANG_INTERRUPT" in prompt:
                emit({"type": "item.started", "item": {"id": "it_hang", "type": "agent_message", "text": "Working..."}})
                time.sleep(30)
            else:
                emit({"type": "item.started", "item": {"id": "it_big", "type": "command_execution", "command": "cat huge", "aggregated_output": "Z" * 160000}})
                emit({"type": "item.started", "item": {"id": "it_open", "type": "agent_message", "text": "Partial stream"}})
                emit({"type": "turn.completed", "usage": {}})
            """,
            version="codex-cli 0.175.0",
            extra_imports="time",
            app_server_help=False,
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


if __name__ == "__main__":
    unittest.main()
