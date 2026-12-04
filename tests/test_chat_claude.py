from __future__ import annotations

import base64
import json
import os
import unittest

from orca_lite import __version__
from orca_lite.chat.common import _truncate_tool_output
from orca_lite.chat.discovery import discover_available_models, discover_slash_commands

from tests.fake_clis import create_mock_claude, write_claude_script
from tests.helpers import ChatTestBase, RawWSClient, SAMPLE_GIF, SAMPLE_PNG


class TestClaudeChat(ChatTestBase):
    def test_claude_stream_json_approval_rename_and_reconnect(self) -> None:
        log_file = self.tmp_dir / "claude_log.jsonl"
        create_mock_claude(self.fake_bin, log_file)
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

    def test_claude_mid_turn_steer_and_rewind_mid_and_first_turn(self) -> None:
        log_file = self.tmp_dir / "claude_v3_log.jsonl"
        create_mock_claude(self.fake_bin, log_file)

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

    def test_claude_send_steer_and_image_only_with_attachments(self) -> None:
        log_file = self.tmp_dir / "claude_img_log.jsonl"
        create_mock_claude(self.fake_bin, log_file)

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
            png_b64 = base64.b64encode(SAMPLE_PNG).decode("ascii")
            gif_b64 = base64.b64encode(SAMPLE_GIF).decode("ascii")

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

    def test_claude_ask_user_question_exit_plan_mode_and_allow_session_permissions(self) -> None:
        log_file = self.tmp_dir / "claude_v5_log.jsonl"
        write_claude_script(
            self.fake_bin,
            """
            emit({"type": "system", "subtype": "init", "session_id": "cl_v5_sid", "model": "claude-sonnet-4-6"})

            turn = 0
            for msg in iter_stdin():
                record({"kind": "stdin", "msg": msg})
                if msg.get("type") == "control_request":
                    continue
                if msg.get("type") != "user":
                    continue
                turn += 1
                if turn == 2:
                    emit({
                        "type": "result",
                        "subtype": "interrupted",
                        "is_error": False,
                        "duration_ms": 95,
                        "session_id": "cl_v5_sid",
                    })
                    continue

                emit({
                    "type": "stream_event",
                    "event": {
                        "type": "content_block_start",
                        "index": 0,
                        "content_block": {"type": "tool_use", "id": "toolu_edit_1", "name": "Edit", "input": {}},
                    },
                })
                emit({
                    "type": "assistant",
                    "uuid": "uuid_v5_1",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "toolu_edit_1",
                                "name": "Edit",
                                "input": {"file_path": "app.py", "old_string": "a\\nb\\n", "new_string": "a\\nc\\nd\\n"},
                            },
                            {
                                "type": "tool_use",
                                "id": "toolu_todo_1",
                                "name": "TodoWrite",
                                "input": {
                                    "todos": [
                                        {"content": "Step 1", "status": "in_progress", "activeForm": "Doing step 1"},
                                        {"content": "Step 2", "status": "completed"},
                                    ]
                                },
                            },
                            {
                                "type": "tool_use",
                                "id": "toolu_mcp_1",
                                "name": "mcp__github__list_issues",
                                "input": {"repo": "orca-lite"},
                            },
                        ],
                    },
                })

                emit({
                    "type": "control_request",
                    "request_id": "req_q_1",
                    "request": {
                        "subtype": "can_use_tool",
                        "tool_name": "AskUserQuestion",
                        "input": {
                            "questions": [
                                {
                                    "header": "Database",
                                    "question": "Which DB?",
                                    "multiSelect": False,
                                    "options": [
                                        {"label": "SQLite", "description": "Local file"},
                                        {"label": "Postgres", "description": "Server"},
                                    ],
                                },
                                {
                                    "header": "Features",
                                    "question": "Pick features",
                                    "multiSelect": True,
                                    "options": [
                                        {"label": "Auth", "description": "Token auth"},
                                        {"label": "Diff", "description": "Diff view"},
                                    ],
                                },
                            ]
                        },
                    },
                })
                for obj in iter_stdin():
                    record({"kind": "reply", "msg": obj})
                    if obj.get("type") == "control_response" and (obj.get("response") or {}).get("request_id") == "req_q_1":
                        break

                emit({
                    "type": "control_request",
                    "request_id": "req_bash_1",
                    "request": {
                        "subtype": "can_use_tool",
                        "tool_name": "Bash",
                        "input": {"command": "pytest -q"},
                        "permission_suggestions": [
                            {"type": "addRules", "destination": "userSettings", "rules": [{"toolName": "Bash", "ruleContent": "pytest:*"}]}
                        ],
                    },
                })
                for obj in iter_stdin():
                    record({"kind": "reply", "msg": obj})
                    if obj.get("type") == "control_response" and (obj.get("response") or {}).get("request_id") == "req_bash_1":
                        break

                emit({
                    "type": "control_request",
                    "request_id": "req_plan_1",
                    "request": {
                        "subtype": "can_use_tool",
                        "tool_name": "ExitPlanMode",
                        "input": {"plan": "1. Refactor\\n2. Test"},
                    },
                })
                saw_plan_resp = False
                saw_mode_req = False
                for obj in iter_stdin():
                    record({"kind": "reply", "msg": obj})
                    if obj.get("type") == "control_response" and (obj.get("response") or {}).get("request_id") == "req_plan_1":
                        saw_plan_resp = True
                    if obj.get("type") == "control_request" and (obj.get("request") or {}).get("subtype") == "set_permission_mode":
                        saw_mode_req = True
                    if saw_plan_resp and saw_mode_req:
                        break

                emit({"type": "system", "subtype": "compact_boundary"})
                emit({"type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 3, "error": "overloaded"})
                emit({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed_warning"}})
                big_output = "Z" * 150000
                emit({
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "toolu_edit_1", "content": big_output, "is_error": False}
                        ],
                    },
                })
                emit({
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "duration_ms": 420,
                    "total_cost_usd": 0.0123,
                    "num_turns": 2,
                    "usage": {
                        "input_tokens": 1200,
                        "output_tokens": 300,
                        "cache_read_input_tokens": 4000,
                        "cache_creation_input_tokens": 500,
                    },
                    "modelUsage": {
                        "claude-sonnet-4-6": {
                            "inputTokens": 1200,
                            "outputTokens": 300,
                            "cacheReadInputTokens": 4000,
                            "cacheCreationInputTokens": 500,
                            "contextWindow": 200000,
                        }
                    },
                    "session_id": "cl_v5_sid",
                })
            """,
            version="2.1.400 (Claude Code)",
            log_file=log_file,
        )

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
        write_claude_script(
            self.fake_bin,
            """
            record(1)
            req = json.loads(sys.stdin.readline())
            reply_init(
                req,
                models=[{"value": "claude-sonnet-4-6", "displayName": "Sonnet 4.6"}],
                commands=[{"name": "compact", "description": "Compact context"}],
            )
            sys.stdin.read()
            """,
            log_file=spawn_count_file,
            handle_version=False,
        )

        cmds = discover_slash_commands("claude", cwd=str(self.repo_dir), force_refresh=True)
        self.assertEqual([c["name"] for c in cmds], ["compact"])
        models = discover_available_models(self.app.store, force_refresh=False)
        self.assertTrue(any(m["id"] == "claude-sonnet-4-6" for m in models["claude"]))
        spawns = [line for line in spawn_count_file.read_text(encoding="utf-8").splitlines() if line]
        self.assertEqual(len(spawns), 1)

    def test_claude_primary_context_usage_background_subagent_and_activity(self) -> None:
        write_claude_script(
            self.fake_bin,
            """
            for msg in iter_stdin():
                if msg.get("type") == "control_request":
                    reply_init(msg)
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
            handle_version=False,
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


if __name__ == "__main__":
    unittest.main()
