from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock
from typing import Any, Dict, List, Optional

from orca_lite.chat.claude_adapter import ClaudeStreamAdapter
from orca_lite.chat.codex_adapter import CodexAppServerAdapter
from orca_lite.chat.codex_exec import CodexExecAdapter
from orca_lite.chat.process import _BaseChatAdapter, _close_proc_pipes, _kill_process_group, _spawn_pipe_process, _write_json_line
from orca_lite.chat.session import ChatManager
from orca_lite.models import (
    Attachment,
    PendingApproval,
    PermissionMode,
    SessionStatus,
    ValidationError,
    utc_now_iso,
)
from orca_lite.store import Store

from tests.fake_clis import create_mock_claude, create_mock_codex_exec_only, write_codex_script
from tests.helpers import ChatTestBase, RawWSClient, create_legacy_v1_db


def _make_approval(session_id: str, request_id: str) -> PendingApproval:
    return PendingApproval(
        request_id=request_id,
        session_id=session_id,
        tool_name="Bash",
        title="Approve Bash",
        summary="echo hi",
        input={"command": "echo hi"},
        status="pending",
        created_at=utc_now_iso(),
    )


class TestChatReliability(ChatTestBase):
    def test_resolve_approval_and_interrupt_do_not_clobber_idle_or_new_approval(self) -> None:
        create_mock_claude(self.fake_bin, self.tmp_dir / "unused_cl.jsonl")
        session = self.app.chat_manager.create_session(
            worktree_id=self.wt_id,
            cwd=str(self.repo_dir),
            agent_type="claude",
            check_binary=False,
        )
        self.app.store.create_session(session.record)
        try:
            class _RacingAdapter(_BaseChatAdapter):
                def __init__(self) -> None:
                    self.mode = "idle"

                def is_alive(self) -> bool:
                    return True

                def resolve_approval(
                    self,
                    request_id: str,
                    decision: str,
                    message: str = "",
                    answers: Optional[Dict[str, Any]] = None,
                ) -> None:
                    if self.mode == "idle":
                        session.clear_pending_approvals()
                        session.set_status(SessionStatus.IDLE)
                    elif self.mode == "next_approval":
                        session.register_approval(_make_approval(session.record.id, "req-2"))

                def interrupt(self) -> None:
                    if self.mode == "interrupt_idle":
                        session.set_status(SessionStatus.IDLE)
                    elif self.mode == "interrupt_approval":
                        session.register_approval(_make_approval(session.record.id, "req-intr-2"))

            adapter = _RacingAdapter()
            session._adapter = adapter

            session.register_approval(_make_approval(session.record.id, "req-1"))
            self.assertEqual(session.status, SessionStatus.NEEDS_INPUT)
            session.resolve_approval("req-1", "allow")
            self.assertEqual(session.status, SessionStatus.IDLE)

            adapter.mode = "next_approval"
            session.register_approval(_make_approval(session.record.id, "req-1b"))
            session.resolve_approval("req-1b", "allow")
            self.assertEqual(session.status, SessionStatus.NEEDS_INPUT)
            self.assertEqual([a["request_id"] for a in session.pending_approvals_list()], ["req-2"])
            session.clear_pending_approvals()

            adapter.mode = "interrupt_idle"
            session.register_approval(_make_approval(session.record.id, "req-3"))
            session.interrupt()
            self.assertEqual(session.status, SessionStatus.IDLE)

            adapter.mode = "interrupt_approval"
            session.register_approval(_make_approval(session.record.id, "req-4"))
            session.interrupt()
            self.assertEqual(session.status, SessionStatus.NEEDS_INPUT)
            self.assertEqual([a["request_id"] for a in session.pending_approvals_list()], ["req-intr-2"])
        finally:
            self.app.chat_manager.terminate_session(session.record.id)
            self.app.store.delete_session(session.record.id)

    def test_stop_interrupt_and_terminate_unblock_when_stdin_write_is_blocked(self) -> None:
        session = self.app.chat_manager.create_session(
            worktree_id=self.wt_id,
            cwd=str(self.repo_dir),
            agent_type="claude",
            check_binary=False,
        )
        self.app.store.create_session(session.record)
        try:
            adapter = ClaudeStreamAdapter(session)
            sleeper = _spawn_pipe_process([sys.executable, "-c", "import time; time.sleep(30)"], str(self.repo_dir))
            adapter._proc = sleeper
            write_err: List[Exception] = []

            def _blocked_writer() -> None:
                try:
                    _write_json_line(
                        adapter._write_lock,
                        sleeper,
                        {"blob": "x" * (4 * 1024 * 1024)},
                        ValidationError,
                        "closed",
                        "write failed",
                    )
                except Exception as exc:
                    write_err.append(exc)

            writer = threading.Thread(target=_blocked_writer, daemon=True)
            writer.start()
            deadline = time.monotonic() + 3.0
            while not adapter._write_lock.locked() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(adapter._write_lock.locked())

            t0 = time.monotonic()
            adapter.stop()
            elapsed = time.monotonic() - t0
            writer.join(timeout=3.0)
            self.assertFalse(writer.is_alive())
            self.assertLess(elapsed, 4.0)
            self.assertTrue(write_err and isinstance(write_err[0], ValidationError))

            marker_claude = self.tmp_dir / "claude_sigint.txt"
            sig_script = (
                "import signal, sys, time\n"
                "from pathlib import Path\n"
                "p = Path(sys.argv[1])\n"
                "def _h(s, f):\n"
                "    p.write_text('sigint', encoding='utf-8')\n"
                "    sys.exit(0)\n"
                "signal.signal(signal.SIGINT, _h)\n"
                "p.write_text('ready', encoding='utf-8')\n"
                "time.sleep(30)\n"
            )
            sig_proc = _spawn_pipe_process([sys.executable, "-c", sig_script, str(marker_claude)], str(self.repo_dir))
            try:
                deadline = time.monotonic() + 3.0
                while not marker_claude.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                cl_adapter = ClaudeStreamAdapter(session)
                cl_adapter._proc = sig_proc
                cl_adapter._write_lock.acquire()
                try:
                    t1 = time.monotonic()
                    cl_adapter.interrupt()
                    self.assertLess(time.monotonic() - t1, 2.5)
                finally:
                    cl_adapter._write_lock.release()
                sig_proc.wait(timeout=3.0)
                self.assertEqual(marker_claude.read_text(encoding="utf-8"), "sigint")
            finally:
                _kill_process_group(sig_proc, timeout=0.5)
                _close_proc_pipes(sig_proc)

            marker_codex = self.tmp_dir / "codex_sigint.txt"
            sig_proc2 = _spawn_pipe_process([sys.executable, "-c", sig_script, str(marker_codex)], str(self.repo_dir))
            try:
                deadline = time.monotonic() + 3.0
                while not marker_codex.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                cx_adapter = CodexAppServerAdapter(session)
                cx_adapter._proc = sig_proc2
                cx_adapter._handshake_done = True
                cx_adapter._thread_id = "thr_1"
                cx_adapter._turn_id = "turn_1"
                cx_adapter._write_lock.acquire()
                try:
                    t2 = time.monotonic()
                    cx_adapter.interrupt()
                    self.assertLess(time.monotonic() - t2, 2.5)
                finally:
                    cx_adapter._write_lock.release()
                sig_proc2.wait(timeout=3.0)
                self.assertEqual(marker_codex.read_text(encoding="utf-8"), "sigint")
            finally:
                _kill_process_group(sig_proc2, timeout=0.5)
                _close_proc_pipes(sig_proc2)

            unblock_ev = threading.Event()
            holder_entered = threading.Event()

            class _BlockingSendAdapter(_BaseChatAdapter):
                def is_alive(self) -> bool:
                    return not unblock_ev.is_set()

                def stop(self) -> Optional[int]:
                    unblock_ev.set()
                    return -signal.SIGTERM

            session._adapter = _BlockingSendAdapter()

            def _hold_lifecycle() -> None:
                with session._adapter_lifecycle_lock:
                    holder_entered.set()
                    unblock_ev.wait(timeout=5.0)

            holder = threading.Thread(target=_hold_lifecycle, daemon=True)
            holder.start()
            self.assertTrue(holder_entered.wait(timeout=2.0))
            t3 = time.monotonic()
            session.terminate()
            self.assertLess(time.monotonic() - t3, 2.5)
            holder.join(timeout=2.0)
            self.assertFalse(holder.is_alive())
            self.assertEqual(session.status, SessionStatus.EXITED)
        finally:
            self.app.chat_manager.terminate_session(session.record.id)
            self.app.store.delete_session(session.record.id)

    def test_codex_exec_read_only_resume_uses_config_override_and_double_dash(self) -> None:
        create_mock_codex_exec_only(self.fake_bin, self.tmp_dir / "cx_ro.jsonl")
        session = self.app.chat_manager.create_session(
            worktree_id=self.wt_id,
            cwd=str(self.repo_dir),
            agent_type="codex",
            permission_mode=PermissionMode.READ_ONLY.value,
        )
        self.app.store.create_session(session.record)
        try:
            adapter = CodexExecAdapter(session)
            initial_argv = adapter._build_argv()
            self.assertIn("--sandbox", initial_argv)
            self.assertIn("read-only", initial_argv)
            self.assertEqual(initial_argv[-2:], ["--", "-"])

            session.update_record_fields(provider_session_id="thr_exec_resume_1")
            resume_argv = adapter._build_argv()
            self.assertNotIn("--sandbox", resume_argv)
            self.assertIn("-c", resume_argv)
            self.assertIn('sandbox_mode="read-only"', resume_argv)
            self.assertEqual(resume_argv[-3:], ["--", "thr_exec_resume_1", "-"])
        finally:
            self.app.chat_manager.terminate_session(session.record.id)
            self.app.store.delete_session(session.record.id)

    def test_codex_permissions_approval_response_shapes_and_allow_session(self) -> None:
        log_file = self.tmp_dir / "codex_perms_log.jsonl"
        write_codex_script(
            self.fake_bin,
            """
            turn_n = 0
            stdin_iter = iter_stdin()
            for msg in stdin_iter:
                method = msg.get("method")
                rpc_id = msg.get("id")
                params = msg.get("params") or {}
                if method == "initialize":
                    rpc_ok(rpc_id, {"serverInfo": {"name": "codex"}})
                elif method == "initialized":
                    continue
                elif method == "thread/start":
                    rpc_ok(rpc_id, {"thread": {"id": "thr_perm_1", "model": "gpt-5.4"}})
                elif method == "turn/start":
                    turn_n += 1
                    tid = f"turn_perm_{turn_n}"
                    rpc_ok(rpc_id, {"turn": {"id": tid}})
                    rpc_ev("turn/started", {"turn": {"id": tid}})
                    req_rpc_id = 500 + turn_n
                    emit({
                        "jsonrpc": "2.0",
                        "id": req_rpc_id,
                        "method": "item/permissions/requestApproval",
                        "params": {
                            "reason": "Need network and write access",
                            "permissions": {
                                "network": {"enabled": True},
                                "fileSystem": {"write": ["/tmp/out"]},
                            },
                        },
                    })
                    reply = next(stdin_iter)
                    record({"turn": turn_n, "reply": reply})
                    rpc_ev("turn/completed", {"turn": {"id": tid, "status": "completed"}})
            """,
            version="codex-cli 0.172.0",
            log_file=log_file,
            require_app_server=True,
        )

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "codex", "permission_mode": "read_only"},
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]
        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws_chat.recv_json(timeout=3.0)
            for decision in ("allow", "allow_session", "deny"):
                status, _, _ = self.request(
                    "POST", f"/api/sessions/{sid}/messages", body={"text": f"Perm {decision}"}
                )
                self.assertEqual(status, 202)
                evs = self.drain_until(
                    ws_chat,
                    lambda m, _: m.get("type") == "status" and m.get("status") == "needs_input",
                    timeout=5.0,
                )
                appr = next(e["approval"] for e in evs if e.get("type") == "approval_request")
                self.assertEqual(appr["tool_name"], "permissions")
                self.assertTrue(appr["allow_session_supported"])
                self.assertEqual(appr["summary"], "Need network and write access")

                st_res, _, _ = self.request(
                    "POST",
                    f"/api/sessions/{sid}/approvals/{appr['request_id']}",
                    body={"decision": decision},
                )
                self.assertEqual(st_res, 200)
                self.drain_until(
                    ws_chat,
                    lambda m, _: m.get("type") == "status" and m.get("status") == "idle",
                    timeout=5.0,
                )

            entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            self.assertEqual(len(entries), 3)
            expected_perms = {"network": {"enabled": True}, "fileSystem": {"write": ["/tmp/out"]}}
            self.assertEqual(entries[0]["reply"]["result"], {"permissions": expected_perms, "scope": "turn"})
            self.assertEqual(entries[1]["reply"]["result"], {"permissions": expected_perms, "scope": "session"})
            self.assertEqual(entries[2]["reply"]["result"], {"permissions": {}, "scope": "turn"})
        finally:
            ws_chat.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_dead_adapter_spawns_fresh_instance_and_idle_exit_never_clobbers_new_turn(self) -> None:
        log_file = self.tmp_dir / "claude_fresh_log.jsonl"
        create_mock_claude(self.fake_bin, log_file)
        session = self.app.chat_manager.create_session(
            worktree_id=self.wt_id,
            cwd=str(self.repo_dir),
            agent_type="claude",
        )
        self.app.store.create_session(session.record)
        try:
            dead_claude = ClaudeStreamAdapter(session)
            with self.assertRaises(ValidationError):
                dead_claude.send_user_message("should not restart in place")
            self.assertIsNone(dead_claude._proc)

            dead_codex = CodexAppServerAdapter(session)
            with self.assertRaises(ValidationError):
                dead_codex.send_user_message("should not restart in place")
            self.assertIsNone(dead_codex._proc)

            class _DyingReusedAdapter(_BaseChatAdapter):
                def __init__(self) -> None:
                    self.alive = True
                    self.stopped = False

                def is_alive(self) -> bool:
                    return self.alive

                def send_user_message(
                    self, text: str, user_msg_id: Optional[str] = None, attachments: Optional[List[Attachment]] = None
                ) -> None:
                    self.alive = False
                    raise ValidationError("Claude process is not running")

                def stop(self) -> Optional[int]:
                    self.stopped = True
                    self.alive = False
                    return 0

            stale = _DyingReusedAdapter()
            session._adapter = stale
            session.send_user_message("Recover with fresh adapter")
            self.assertTrue(stale.stopped)
            self.assertIsNot(session._adapter, stale)
            self.assertIsInstance(session._adapter, ClaudeStreamAdapter)
            deadline = time.monotonic() + 5.0
            while session.status != SessionStatus.IDLE and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(session.status, SessionStatus.IDLE)

            idle_adapter = session._adapter
            assert idle_adapter is not None
            session.on_adapter_exit(idle_adapter, 1, "idle crash")
            self.assertIsNone(session._adapter)
            self.assertEqual(session.status, SessionStatus.IDLE)
            msgs_after_idle_crash = self.app.store.list_chat_messages(session.record.id)
            self.assertFalse(any(m.kind == "error" for m in msgs_after_idle_crash))

            replacement = _DyingReusedAdapter()
            session._adapter = replacement
            session.set_status(SessionStatus.RUNNING)
            session.register_approval(_make_approval(session.record.id, "req-live"))
            session.on_adapter_exit(idle_adapter, 1, "late stale exit")
            self.assertIs(session._adapter, replacement)
            self.assertEqual(session.status, SessionStatus.NEEDS_INPUT)
            self.assertEqual(len(session.pending_approvals_list()), 1)
        finally:
            self.app.chat_manager.terminate_session(session.record.id)
            self.app.store.delete_session(session.record.id)

    def test_security_rejects_flag_injection_and_null_bytes_and_rolls_back_failed_send_settings(self) -> None:
        create_mock_claude(self.fake_bin, self.tmp_dir / "sec_cl.jsonl")
        create_mock_codex_exec_only(self.fake_bin, self.tmp_dir / "sec_cx.jsonl")

        for bad_sid in ("--dangerously-bypass-approvals-and-sandbox", "-x", "sid\x00bad", "sid\nline"):
            st, _, _ = self.request(
                "POST",
                "/api/sessions",
                body={"worktree_id": self.wt_id, "agent_type": "codex", "provider_session_id": bad_sid},
            )
            self.assertEqual(st, 400, f"Expected 400 for provider_session_id={bad_sid!r}")

        for bad_model in ("-m", "--model", "gpt\x005", "gpt\n5"):
            st, _, _ = self.request(
                "POST",
                "/api/sessions",
                body={"worktree_id": self.wt_id, "agent_type": "claude", "model": bad_model},
            )
            self.assertEqual(st, 400, f"Expected 400 for model={bad_model!r}")

        for bad_effort in ("-high", "--effort", "high\x00", "high\n"):
            st, _, _ = self.request(
                "POST",
                "/api/sessions",
                body={"worktree_id": self.wt_id, "agent_type": "claude", "reasoning_effort": bad_effort},
            )
            self.assertEqual(st, 400, f"Expected 400 for reasoning_effort={bad_effort!r}")

        st_ok, _, created = self.request(
            "POST",
            "/api/sessions",
            body={
                "worktree_id": self.wt_id,
                "agent_type": "claude",
                "model": "claude-sonnet-4-6",
                "permission_mode": "full",
            },
        )
        self.assertEqual(st_ok, 201)
        sid = created["session"]["id"]
        ws_chat = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws_chat.recv_json(timeout=3.0)
            for bad_model in ("--dangerously-skip-permissions", "bad\x00model", "bad\nmodel"):
                st_patch, _, _ = self.request("PATCH", f"/api/sessions/{sid}", body={"model": bad_model})
                self.assertEqual(st_patch, 400)
                st_msg, _, _ = self.request(
                    "POST", f"/api/sessions/{sid}/messages", body={"text": "hi", "model": bad_model}
                )
                self.assertEqual(st_msg, 400)

            st_eff, _, _ = self.request("PATCH", f"/api/sessions/{sid}", body={"reasoning_effort": "-low"})
            self.assertEqual(st_eff, 400)

            ws_chat.send_json({"type": "send", "text": "hi", "model": "bad\x00ws"})
            err_ev = ws_chat.recv_json(timeout=3.0)
            self.assertEqual(err_ev["type"], "error")
            ws_chat.send_json({"type": "send", "text": "hi", "model": "--injected"})
            err_ev2 = ws_chat.recv_json(timeout=3.0)
            self.assertEqual(err_ev2["type"], "error")

            live = self.app.chat_manager.get(sid)
            assert live is not None

            with mock.patch.object(
                ClaudeStreamAdapter, "send_user_message", side_effect=ValidationError("simulated send failure")
            ):
                with self.assertRaises(ValidationError):
                    live.send_user_message(
                        "fail with setting updates",
                        setting_updates={"model": "claude-opus-4-6", "permission_mode": "read_only"},
                    )
            reloaded = self.app.store.get_session(sid)
            assert reloaded is not None
            self.assertEqual(reloaded.model, "claude-sonnet-4-6")
            self.assertEqual(reloaded.permission_mode, "full")
            self.assertEqual(live.record.model, "claude-sonnet-4-6")
            self.assertEqual(live.record.permission_mode, "full")
            self.assertEqual(self.app.store.list_chat_messages(sid), [])
        finally:
            ws_chat.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_codex_fast_turn_completed_does_not_resurrect_stale_turn_id(self) -> None:
        session = self.app.chat_manager.create_session(
            worktree_id=self.wt_id,
            cwd=str(self.repo_dir),
            agent_type="codex",
            check_binary=False,
        )
        self.app.store.create_session(session.record)
        try:
            user_msg = self.app.store.append_chat_message(
                session_id=session.record.id, role="user", kind="text", content="fast turn"
            )
            adapter = CodexAppServerAdapter(session)
            adapter._handshake_done = True
            adapter._thread_id = "thr_fast_1"
            adapter.is_alive = lambda: True

            def _fast_rpc(method: str, params: Dict[str, Any], timeout: float = 10.0, **kwargs: Any) -> Dict[str, Any]:
                if method == "turn/start":
                    adapter._handle_turn_completed({"turn": {"id": "turn_fast_1", "status": "completed"}})
                    return {"turn": {"id": "turn_fast_1"}}
                return {}

            adapter._rpc_call = _fast_rpc
            adapter.send_user_message("fast turn", user_msg_id=user_msg.id)
            self.assertIsNone(adapter._turn_id)
            saved_msg = self.app.store.get_chat_message(user_msg.id)
            assert saved_msg is not None
            self.assertEqual(saved_msg.metadata.get("turn_id"), "turn_fast_1")

            adapter.send_user_message("fast turn without msg id", user_msg_id=None)
            self.assertIsNone(adapter._turn_id)
        finally:
            self.app.chat_manager.terminate_session(session.record.id)
            self.app.store.delete_session(session.record.id)

    def test_codex_exec_immediate_followup_on_idle_never_hits_409(self) -> None:
        log_file = self.tmp_dir / "codex_exec_rapid_log.jsonl"
        create_mock_codex_exec_only(self.fake_bin, log_file)

        turn2_result: List[Any] = []
        turn2_done = threading.Event()
        idle_count = 0

        def _on_status(sid: str, wt_id: str, st: SessionStatus, exit_code: Optional[int]) -> None:
            nonlocal idle_count
            if st != SessionStatus.IDLE:
                return
            idle_count += 1
            if idle_count == 1:
                try:
                    live_sess = self.app.chat_manager.get(sid)
                    assert live_sess is not None
                    live_sess.send_user_message("Immediate turn two")
                    turn2_result.append("ok")
                except Exception as exc:
                    turn2_result.append(exc)
            elif idle_count >= 2:
                turn2_done.set()

        session = self.app.chat_manager.create_session(
            worktree_id=self.wt_id,
            cwd=str(self.repo_dir),
            agent_type="codex",
        )
        session._on_status_change = _on_status
        session._use_codex_exec_fallback = True
        self.app.store.create_session(session.record)
        try:
            session.send_user_message("First exec turn")
            self.assertTrue(turn2_done.wait(timeout=8.0))
            self.assertEqual(turn2_result, ["ok"])
            texts = [
                m.content
                for m in self.app.store.list_chat_messages(session.record.id)
                if m.role == "assistant" and m.kind == "text"
            ]
            self.assertIn("Exec fallback reply: Immediate turn two", texts)
        finally:
            self.app.chat_manager.terminate_session(session.record.id)
            self.app.store.delete_session(session.record.id)

    def test_claude_rewind_pending_resume_at_persists_across_restart_and_failed_send(self) -> None:
        legacy_db = self.tmp_dir / "legacy_rewind.db"
        create_legacy_v1_db(legacy_db)
        migrated_store = Store(str(legacy_db))
        try:
            cols = {row["name"] for row in migrated_store._conn.execute("PRAGMA table_info(sessions)").fetchall()}
            self.assertIn("pending_resume_at", cols)
        finally:
            migrated_store.close()

        log_file = self.tmp_dir / "claude_rewind_persist.jsonl"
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
            st1, _, _ = self.request("POST", f"/api/sessions/{sid}/messages", body={"text": "Turn 1"})
            self.assertEqual(st1, 202)
            self.drain_until(ws_chat, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)

            st2, _, sent2 = self.request("POST", f"/api/sessions/{sid}/messages", body={"text": "Turn 2"})
            self.assertEqual(st2, 202)
            msg2_id = sent2["message"]["id"]
            self.drain_until(ws_chat, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)

            st_rw, _, _ = self.request("POST", f"/api/sessions/{sid}/rewind", body={"message_id": msg2_id})
            self.assertEqual(st_rw, 200)
            db_rec = self.app.store.get_session(sid)
            assert db_rec is not None
            self.assertEqual(db_rec.pending_resume_at, "asst_uuid_1")
        finally:
            ws_chat.close()

        self.app.chat_manager.terminate_session(sid)

        restarted_mgr = ChatManager(store=self.app.store)
        try:
            reloaded_sess = restarted_mgr.get_or_load(sid)
            self.assertEqual(reloaded_sess.record.pending_resume_at, "asst_uuid_1")

            with mock.patch("orca_lite.chat.claude_adapter.resolve_binary", return_value=None):
                with self.assertRaises(ValidationError):
                    reloaded_sess.send_user_message("Should fail with missing claude")

            still_rec = self.app.store.get_session(sid)
            assert still_rec is not None
            self.assertEqual(still_rec.pending_resume_at, "asst_uuid_1")

            with mock.patch.object(ClaudeStreamAdapter, "send_user_message", side_effect=ValidationError("broken pipe")):
                with self.assertRaises(ValidationError):
                    reloaded_sess.send_user_message("Should fail after start")

            still_rec2 = self.app.store.get_session(sid)
            assert still_rec2 is not None
            self.assertEqual(still_rec2.pending_resume_at, "asst_uuid_1")

            reloaded_sess.send_user_message("Recovered turn after restart")
            deadline = time.monotonic() + 6.0
            while reloaded_sess.status != SessionStatus.IDLE and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(reloaded_sess.status, SessionStatus.IDLE)

            cleared_rec = self.app.store.get_session(sid)
            assert cleared_rec is not None
            self.assertEqual(cleared_rec.pending_resume_at, "")

            entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            spawns = [e for e in entries if e["kind"] == "spawn" and "--include-partial-messages" in e["argv"]]
            self.assertIn("--resume-session-at", spawns[-1]["argv"])
            self.assertIn("asst_uuid_1", spawns[-1]["argv"])
        finally:
            restarted_mgr.shutdown_all()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_expired_approval_payloads_cleared_on_turn_completion(self) -> None:
        cl_session = self.app.chat_manager.create_session(
            worktree_id=self.wt_id,
            cwd=str(self.repo_dir),
            agent_type="claude",
            check_binary=False,
        )
        cx_session = self.app.chat_manager.create_session(
            worktree_id=self.wt_id,
            cwd=str(self.repo_dir),
            agent_type="codex",
            check_binary=False,
        )
        self.app.store.create_session(cl_session.record)
        self.app.store.create_session(cx_session.record)
        try:
            cl_adapter = ClaudeStreamAdapter(cl_session)
            cl_adapter._handle_control_request({
                "request_id": "req_stale_cl",
                "request": {
                    "subtype": "can_use_tool",
                    "tool_name": "Bash",
                    "input": {"command": "echo stale"},
                },
            })
            self.assertIn("req_stale_cl", cl_adapter._approval_inputs)
            cl_adapter._handle_result({"type": "result", "subtype": "success", "is_error": False})
            self.assertEqual(cl_adapter._approval_inputs, {})

            cx_adapter = CodexAppServerAdapter(cx_session)
            cx_adapter._handle_server_request(
                99,
                "item/commandExecution/requestApproval",
                {"command": "echo stale"},
            )
            self.assertIn("rpc-99", cx_adapter._approval_rpc_ids)
            cx_adapter._handle_turn_completed({"turn": {"id": "turn_done", "status": "completed"}})
            self.assertEqual(cx_adapter._approval_rpc_ids, {})
        finally:
            self.app.chat_manager.terminate_session(cl_session.record.id)
            self.app.chat_manager.terminate_session(cx_session.record.id)
            self.app.store.delete_session(cl_session.record.id)
            self.app.store.delete_session(cx_session.record.id)


if __name__ == "__main__":
    unittest.main()
