from __future__ import annotations

import base64
import json
import os
import subprocess
import unittest
from typing import Any, List, Optional

from orca_lite.chat.claude_adapter import ClaudeStreamAdapter
from orca_lite.chat.codex_exec import CodexExecAdapter
from orca_lite.chat.common import _build_tool_metadata, _summarize_codex_item_data
from orca_lite.chat.process import _BaseChatAdapter
from orca_lite.models import ConflictError, SessionStatus

from tests.fake_clis import (
    create_mock_claude,
    create_mock_codex_exec_only,
    write_claude_script,
    write_codex_script,
)
from tests.helpers import ChatTestBase, RawWSClient, SAMPLE_PNG


class TestChatLifecycle(ChatTestBase):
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

    def test_terminal_mode_rejection_for_chat_agents_and_opencode_removed(self) -> None:
        create_mock_claude(self.fake_bin, self.tmp_dir / "cl_rej.jsonl")
        create_mock_codex_exec_only(self.fake_bin, self.tmp_dir / "cx_rej.jsonl")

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

    def test_review_regressions_concurrency_rollback_resolved_model_interrupt_and_refresh(self) -> None:
        log_file = self.tmp_dir / "claude_review_log.jsonl"
        create_mock_claude(self.fake_bin, log_file)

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

        write_claude_script(self.fake_bin, "sys.exit(1)", version="2.1.400 (Claude Code)")
        st_h1, _, h1 = self.request("GET", "/api/health?refresh=1")
        self.assertEqual(st_h1, 200)
        self.assertEqual(h1["available_models"]["claude"], [])

        write_claude_script(
            self.fake_bin,
            """
            req = json.loads(sys.stdin.readline())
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
            version="2.1.401 (Claude Code)",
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

    def test_claude_and_codex_turn_end_fork_with_attachment_cloning(self) -> None:
        claude_log = self.tmp_dir / "fork_claude_log.jsonl"
        write_claude_script(
            self.fake_bin,
            """
            sid = "claude-forked-sid-999" if "--fork-session" in args else "claude-parent-sid-111"
            record({"kind": "argv", "argv": args})
            emit({"type": "system", "subtype": "init", "session_id": sid, "model": "claude-sonnet-4-6"})
            turn = 0
            for msg in iter_stdin():
                if msg.get("type") == "user":
                    turn += 1
                    emit({
                        "type": "assistant",
                        "uuid": f"asst-uuid-{sid}-{turn}",
                        "message": {"role": "assistant", "content": [{"type": "text", "text": f"Reply {turn} from {sid}"}]},
                    })
                    emit({"type": "result", "subtype": "success", "session_id": sid, "duration_ms": 100})
            """,
            log_file=claude_log,
            handle_version=False,
        )

        st_c, _, body_c = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude", "title": "Main Analysis"},
        )
        self.assertEqual(st_c, 201)
        parent_id = body_c["session"]["id"]

        png_b64 = base64.b64encode(SAMPLE_PNG).decode("ascii")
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
            self.assertEqual(raw_att, SAMPLE_PNG)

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
        write_codex_script(
            self.fake_bin,
            """
            turn_n = 0
            for msg in iter_stdin():
                method = msg.get("method")
                req_id = msg.get("id")
                if method == "initialize":
                    rpc_ok(req_id, {})
                elif method == "thread/start":
                    rpc_ok(req_id, {"thread": {"id": "codex-thr-parent"}})
                elif method == "turn/start":
                    turn_n += 1
                    tid = f"codex-turn-{turn_n}"
                    rpc_ok(req_id, {"turn": {"id": tid}})
                    rpc_ev("item/agentMessage/delta", {"itemId": f"item-{turn_n}", "delta": f"Codex reply {turn_n}"})
                    rpc_ev("turn/completed", {"turn": {"id": tid, "status": "completed"}})
                elif method == "thread/fork":
                    params = msg.get("params") or {}
                    record(params)
                    new_id = "codex-thr-fork-mid" if params.get("lastTurnId") else "codex-thr-fork-end"
                    rpc_ok(req_id, {"thread": {"id": new_id}})
            """,
            log_file=codex_log,
            handle_version=False,
            app_server_help=False,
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
                    "data_base64": base64.b64encode(SAMPLE_PNG).decode("ascii"),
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
        create_mock_claude(self.fake_bin, log_file)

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
        write_claude_script(
            self.fake_bin,
            """
            for _ in iter_stdin():
                emit({"type": "system", "subtype": "init", "session_id": "cl-sub-sid", "model": "claude-sonnet-4-6"})
                emit({
                    "type": "assistant",
                    "uuid": "main-uuid-call",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "id": "toolu_sub_a", "name": "Agent", "input": {"subagent_type": "Explore", "description": "Inspect auth flow", "model": "claude-haiku-4-5", "prompt": "Check auth"}},
                            {"type": "tool_use", "id": "toolu_sub_b", "name": "Task", "input": {"subagent_type": "Reviewer", "description": "Audit store SQL", "prompt": "Audit SQL"}},
                        ],
                    },
                })
                emit({"type": "stream_event", "parent_tool_use_id": "toolu_sub_a", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}})
                emit({"type": "stream_event", "parent_tool_use_id": "toolu_sub_b", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}})
                emit({"type": "stream_event", "parent_tool_use_id": "toolu_sub_a", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Alpha "}}})
                emit({"type": "stream_event", "parent_tool_use_id": "toolu_sub_b", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Beta "}}})
                emit({"type": "stream_event", "parent_tool_use_id": "toolu_sub_a", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "done."}}})
                emit({"type": "stream_event", "parent_tool_use_id": "toolu_sub_b", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "done."}}})
                emit({
                    "type": "assistant",
                    "parent_tool_use_id": "toolu_sub_a",
                    "uuid": "sub-uuid-a-should-not-leak",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": "Alpha done."},
                            {"type": "tool_use", "id": "toolu_child_read", "name": "Read", "input": {"file_path": "orca_lite/server.py"}},
                        ],
                    },
                })
                emit({
                    "type": "user",
                    "parent_tool_use_id": "toolu_sub_a",
                    "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_child_read", "content": "ok"}]},
                })
                emit({
                    "type": "assistant",
                    "parent_tool_use_id": "toolu_sub_b",
                    "uuid": "sub-uuid-b-should-not-leak",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "Beta done."}]},
                })
                emit({
                    "type": "user",
                    "message": {"role": "user", "content": [
                        {"type": "tool_result", "tool_use_id": "toolu_sub_a", "content": "Auth looks solid."},
                        {"type": "tool_result", "tool_use_id": "toolu_sub_b", "content": "SQL uses parameters."},
                    ]},
                })
                emit({
                    "type": "assistant",
                    "uuid": "main-uuid-final",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "Both subagents completed cleanly."}]},
                })
                emit({"type": "result", "subtype": "success", "session_id": "cl-sub-sid", "duration_ms": 1200})
                break
            """,
            handle_version=False,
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

        write_codex_script(
            self.fake_bin,
            """
            for msg in iter_stdin():
                method = msg.get("method")
                req_id = msg.get("id")
                if method == "initialize":
                    rpc_ok(req_id, {})
                elif method == "thread/start":
                    rpc_ok(req_id, {"thread": {"id": "thr_main_1"}})
                elif method == "turn/start":
                    rpc_ok(req_id, {"turn": {"id": "turn_main_1"}})
                    evts = [
                        ("turn/started", {"threadId": "thr_main_1", "turn": {"id": "turn_main_1"}}),
                        ("item/started", {"threadId": "thr_main_1", "item": {"id": "call_spawn_1", "type": "collabAgentToolCall", "tool": "spawnAgent", "prompt": "Audit auth module", "model": "gpt-5", "receiverThreadIds": ["thr_sub_1"], "status": "inProgress"}}),
                        ("item/completed", {"threadId": "thr_main_1", "item": {"id": "act_1", "type": "subAgentActivity", "agentThreadId": "thr_sub_1", "agentPath": "agents/auditor", "kind": "exploring", "model": "gpt-5"}}),
                        ("turn/started", {"threadId": "thr_sub_1", "turn": {"id": "turn_sub_1"}}),
                        ("item/completed", {"threadId": "thr_sub_1", "item": {"id": "cmd_1", "type": "commandExecution", "command": "pytest -q", "exitCode": 0, "aggregatedOutput": "ok"}}),
                        ("turn/completed", {"threadId": "thr_sub_1", "turn": {"id": "turn_sub_1", "status": "completed"}}),
                        ("item/completed", {"threadId": "thr_main_1", "item": {"id": "call_spawn_1", "type": "collabAgentToolCall", "tool": "spawnAgent", "prompt": "Audit auth module", "model": "gpt-5", "receiverThreadIds": ["thr_sub_1"], "agentsStates": {"thr_sub_1": {"status": "completed", "message": "No auth flaws found."}}, "status": "completed"}}),
                        ("item/completed", {"threadId": "thr_main_1", "item": {"id": "msg_final", "type": "agentMessage", "text": "Codex coordinator summary."}}),
                        ("turn/completed", {"threadId": "thr_main_1", "turn": {"id": "turn_main_1", "status": "completed"}}),
                    ]
                    for m_name, p_obj in evts:
                        rpc_ev(m_name, p_obj)
            """,
            handle_version=False,
            app_server_help=False,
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
        write_claude_script(
            self.fake_bin,
            """
            record({"pid": os.getpid(), "argv": args})
            for msg in iter_stdin():
                if msg.get("type") == "control_request":
                    reply_init(msg)
                    continue
                if msg.get("type") == "user":
                    emit({"type": "system", "subtype": "init", "session_id": "cl_perm_restart_1", "model": "claude-sonnet-4-6"})
                    emit({
                        "type": "control_request",
                        "request_id": "req_perm_gate",
                        "request": {
                            "subtype": "can_use_tool",
                            "tool_name": "AskUserQuestion",
                            "input": {"questions": [{"question": "Ready?", "options": [{"label": "Yes"}]}]},
                        },
                    })
                    for obj in iter_stdin():
                        if obj.get("type") == "control_response" and (obj.get("response") or {}).get("request_id") == "req_perm_gate":
                            break
                    emit({"type": "assistant", "uuid": "u_pr_1", "message": {"content": [{"type": "text", "text": "Done"}]}})
                    emit({"type": "result", "session_id": "cl_perm_restart_1", "is_error": False})
            """,
            log_file=spawn_log,
            handle_version=False,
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
        write_codex_script(
            self.fake_bin,
            """
            for msg in iter_stdin():
                method = msg.get("method")
                rpc_id = msg.get("id")
                if method == "initialize":
                    rpc_ok(rpc_id, {"serverInfo": {"name": "codex"}})
                elif method == "thread/start":
                    rpc_ok(rpc_id, {"thread": {"id": "thr_empty_1", "model": "gpt-5.4"}})
                elif method == "turn/start":
                    rpc_ok(rpc_id, {"turn": {"id": "turn_empty_1"}})
                    rpc_ev("turn/started", {"threadId": "thr_empty_1", "turn": {"id": "turn_empty_1"}})
                    rpc_ev("item/started", {"threadId": "thr_empty_1", "item": {"id": "rs_empty_1", "type": "reasoning", "summary": [], "content": []}})
                    rpc_ev("item/completed", {"threadId": "thr_empty_1", "item": {"id": "rs_empty_1", "type": "reasoning", "summary": [], "content": []}})
                    rpc_ev("item/started", {"threadId": "thr_empty_1", "item": {"id": "rs_ws_2", "type": "reasoning", "summary": []}})
                    rpc_ev("item/reasoning/summaryTextDelta", {"threadId": "thr_empty_1", "itemId": "rs_ws_2", "delta": "   \\n"})
                    rpc_ev("item/completed", {"threadId": "thr_empty_1", "item": {"id": "rs_ws_2", "type": "reasoning", "summary": []}})
                    rpc_ev("item/started", {"threadId": "thr_empty_1", "item": {"id": "rs_real_3", "type": "reasoning", "summary": []}})
                    rpc_ev("item/reasoning/summaryTextDelta", {"threadId": "thr_empty_1", "itemId": "rs_real_3", "delta": "Real thought"})
                    rpc_ev("item/completed", {"threadId": "thr_empty_1", "item": {"id": "rs_real_3", "type": "reasoning", "summary": [{"text": "Real thought"}]}})
                    rpc_ev("item/started", {"threadId": "thr_empty_1", "item": {"id": "pl_empty", "type": "plan"}})
                    rpc_ev("item/completed", {"threadId": "thr_empty_1", "item": {"id": "pl_empty", "type": "plan", "text": ""}})
                    rpc_ev("item/started", {"threadId": "thr_empty_1", "item": {"id": "am_empty", "type": "agentMessage"}})
                    rpc_ev("item/completed", {"threadId": "thr_empty_1", "item": {"id": "am_empty", "type": "agentMessage", "text": "   "}})
                    rpc_ev("item/started", {"threadId": "thr_empty_1", "item": {"id": "am_real", "type": "agentMessage"}})
                    rpc_ev("item/agentMessage/delta", {"threadId": "thr_empty_1", "itemId": "am_real", "delta": "Final answer"})
                    rpc_ev("item/completed", {"threadId": "thr_empty_1", "item": {"id": "am_real", "type": "agentMessage", "text": "Final answer"}})
                    rpc_ev("turn/completed", {"threadId": "thr_empty_1", "turn": {"id": "turn_empty_1", "status": "completed"}})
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

        write_claude_script(
            self.fake_bin,
            """
            for msg in iter_stdin():
                if msg.get("type") == "control_request":
                    reply_init(msg)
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
            handle_version=False,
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

        write_codex_script(
            self.fake_bin,
            """
            for msg in iter_stdin():
                method = msg.get("method")
                rpc_id = msg.get("id")
                if method == "initialize":
                    rpc_ok(rpc_id, {"serverInfo": {"name": "codex"}})
                elif method == "thread/start":
                    rpc_ok(rpc_id, {"thread": {"id": "thr_race_main", "model": "gpt-6-luna"}})
                elif method == "turn/start":
                    rpc_ok(rpc_id, {"turn": {"id": "turn_race_1"}})
                    rpc_ev("turn/started", {"threadId": "thr_race_main", "turn": {"id": "turn_race_1"}})
                    rpc_ev("item/started", {"threadId": "thr_race_main", "item": {"id": "call_sp_empty", "type": "collabAgentToolCall", "tool": "spawnAgent", "prompt": "Audit auth", "receiverThreadIds": []}})
                    rpc_ev("thread/started", {"thread": {"id": "thr_race_child", "agentNickname": "auth_audit", "source": {"subAgent": {"thread_spawn": {"parent_thread_id": "thr_race_main", "agent_path": "/root/auth_audit"}}}}})
                    rpc_ev("item/completed", {"threadId": "thr_race_main", "item": {"id": "call_sp_empty", "type": "collabAgentToolCall", "tool": "spawnAgent", "prompt": "Audit auth", "status": "completed", "receiverThreadIds": ["thr_race_child"], "agentsStates": {"thr_race_child": {"status": "running"}}}})
                    rpc_ev("item/completed", {"threadId": "thr_race_main", "item": {"id": "sa_done_race", "type": "subAgentActivity", "kind": "completed", "agentThreadId": "thr_race_child", "agentPath": "/root/auth_audit"}})
                    rpc_ev("item/completed", {"threadId": "thr_race_main", "item": {"id": "sa_late_start", "type": "subAgentActivity", "kind": "started", "agentThreadId": "thr_race_child", "agentPath": "/root/auth_audit"}})
                    rpc_ev("item/completed", {"threadId": "thr_race_main", "item": {"id": "sa_int_1", "type": "subAgentActivity", "kind": "interacted", "agentThreadId": "thr_race_reused", "agentPath": "/root/reused_worker"}})
                    rpc_ev("item/completed", {"threadId": "thr_race_reused", "item": {"id": "c_reused_cmd", "type": "commandExecution", "command": "ls", "exitCode": 0, "status": "completed"}})
                    rpc_ev("turn/completed", {"threadId": "thr_race_main", "turn": {"id": "turn_race_1", "status": "interrupted"}})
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

        write_claude_script(
            self.fake_bin,
            """
            for msg in iter_stdin():
                if msg.get("type") == "control_request":
                    reply_init(msg)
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
            handle_version=False,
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


if __name__ == "__main__":
    unittest.main()
