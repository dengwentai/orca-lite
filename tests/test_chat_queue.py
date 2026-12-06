from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tests.fake_clis import write_claude_script
from tests.helpers import ChatTestBase, RawWSClient


class TestChatQueueAndSteer(ChatTestBase):
    def test_fifo_queue_drain_remove_and_steer(self) -> None:
        received_log = self.tmp_dir / "queue_claude.jsonl"
        write_claude_script(
            self.fake_bin,
            """
            for msg in iter_stdin():
                if msg.get("type") == "user":
                    content = str(msg.get("message", {}).get("content", ""))
                    record({"content": content})
                    if "SLOW_TURN" in content:
                        time.sleep(1.5)
                    emit({"type": "system", "subtype": "init", "session_id": "cl-q-1", "model": "claude-sonnet-5-5"})
                    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": f"Echo: {content}"}]}})
                    emit({"type": "result", "subtype": "success", "is_error": False})
            """,
            log_file=received_log,
            extra_imports="time",
        )

        st_c, _, created = self.request(
            "POST", "/api/sessions", body={"worktree_id": self.wt_id, "agent_type": "claude"}
        )
        self.assertEqual(st_c, 201)
        sid = created["session"]["id"]
        ws = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            snap = ws.recv_json(timeout=3.0)
            self.assertEqual(snap["queue"], {"items": [], "paused": False})

            st1, _, b1 = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "SLOW_TURN first", "queue_if_busy": True},
            )
            self.assertEqual(st1, 202)
            self.assertFalse(b1["queued"])

            st2, _, b2 = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "second queued", "queue_if_busy": True},
            )
            self.assertEqual(st2, 202)
            self.assertTrue(b2["queued"])
            q2_id = b2["queued"]["id"]

            st3, _, b3 = self.request(
                "POST",
                f"/api/sessions/{sid}/queue",
                body={"text": "third drop me"},
            )
            self.assertEqual(st3, 202)
            self.assertTrue(b3["queued"])
            q3_id = b3["queued"]["id"]
            self.assertEqual(len(b3["queue"]["items"]), 2)

            st_del, _, b_del = self.request("DELETE", f"/api/sessions/{sid}/queue/{q3_id}")
            self.assertEqual(st_del, 200)
            self.assertEqual([i["id"] for i in b_del["queue"]["items"]], [q2_id])

            self.drain_until(
                ws,
                lambda m, _: m.get("type") == "message_added"
                and m.get("message", {}).get("role") == "assistant"
                and "second queued" in m.get("message", {}).get("content", ""),
                timeout=8.0,
            )
            self.drain_until(ws, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=5.0)

            seen = [json.loads(line)["content"] for line in received_log.read_text().splitlines() if line.strip()]
            self.assertEqual(seen, ["SLOW_TURN first", "second queued"])

            st4, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "SLOW_TURN steer base", "queue_if_busy": True},
            )
            self.assertEqual(st4, 202)
            st5, _, b5 = self.request(
                "POST",
                f"/api/sessions/{sid}/queue",
                body={"text": "urgent steer now"},
            )
            self.assertEqual(st5, 202)
            self.assertTrue(b5["queued"])
            q5_id = b5["queued"]["id"]

            st_steer, _, b_steer = self.request("POST", f"/api/sessions/{sid}/queue/{q5_id}/steer", body={})
            self.assertEqual(st_steer, 202)
            self.assertEqual(b_steer["queue"]["items"], [])
            self.assertTrue(b_steer["message"]["metadata"].get("steered"))

            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                seen_now = [json.loads(line)["content"] for line in received_log.read_text().splitlines() if line.strip()]
                if "urgent steer now" in seen_now:
                    break
                time.sleep(0.05)
            seen_final = [json.loads(line)["content"] for line in received_log.read_text().splitlines() if line.strip()]
            self.assertIn("urgent steer now", seen_final)
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_interrupt_pauses_queue_until_explicit_resume(self) -> None:
        received_log = self.tmp_dir / "pause_claude.jsonl"
        write_claude_script(
            self.fake_bin,
            """
            for msg in iter_stdin():
                if msg.get("type") == "user":
                    content = str(msg.get("message", {}).get("content", ""))
                    record({"content": content})
                    if "HOLD_STOP" in content:
                        time.sleep(1.5)
                    emit({"type": "system", "subtype": "init", "session_id": "cl-pause-1", "model": "claude-sonnet-5-5"})
                    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": f"Done: {content}"}]}})
                    emit({"type": "result", "subtype": "success", "is_error": False})
                elif msg.get("type") == "control_request":
                    req_id = msg.get("request_id", "")
                    emit({"type": "control_response", "response": {"subtype": "success", "request_id": req_id}})
                    emit({"type": "result", "subtype": "error_during_execution", "is_error": False})
            """,
            log_file=received_log,
            extra_imports="time",
        )

        st_c, _, created = self.request(
            "POST", "/api/sessions", body={"worktree_id": self.wt_id, "agent_type": "claude"}
        )
        self.assertEqual(st_c, 201)
        sid = created["session"]["id"]
        ws = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws.recv_json(timeout=3.0)
            st1, _, _ = self.request("POST", f"/api/sessions/{sid}/messages", body={"text": "HOLD_STOP first"})
            self.assertEqual(st1, 202)
            st2, _, b2 = self.request("POST", f"/api/sessions/{sid}/queue", body={"text": "after resume"})
            self.assertEqual(st2, 202)
            self.assertTrue(b2["queued"])

            st_int, _, _ = self.request("POST", f"/api/sessions/{sid}/interrupt", body={})
            self.assertEqual(st_int, 200)
            self.drain_until(ws, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)
            time.sleep(0.3)

            _, _, snap_paused = self.request("GET", f"/api/sessions/{sid}/messages")
            self.assertTrue(snap_paused["queue"]["paused"])
            self.assertEqual(len(snap_paused["queue"]["items"]), 1)
            seen_before = [json.loads(line)["content"] for line in received_log.read_text().splitlines() if line.strip()]
            self.assertEqual(seen_before, ["HOLD_STOP first"])

            st_res, _, _ = self.request("POST", f"/api/sessions/{sid}/queue/resume", body={})
            self.assertEqual(st_res, 200)
            self.drain_until(
                ws,
                lambda m, _: m.get("type") == "message_added"
                and m.get("message", {}).get("role") == "assistant"
                and "after resume" in m.get("message", {}).get("content", ""),
                timeout=8.0,
            )
            self.drain_until(ws, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=5.0)
            _, _, snap_after = self.request("GET", f"/api/sessions/{sid}/messages")
            self.assertEqual(snap_after["queue"], {"items": [], "paused": False})
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_paused_queue_new_idle_message_and_immediate_false(self) -> None:
        received_log = self.tmp_dir / "paused_new_msg.jsonl"
        write_claude_script(
            self.fake_bin,
            """
            for msg in iter_stdin():
                if msg.get("type") == "user":
                    content = str(msg.get("message", {}).get("content", ""))
                    record({"content": content})
                    if "HOLD_PAUSE" in content:
                        time.sleep(1.5)
                    emit({"type": "system", "subtype": "init", "session_id": "cl-pnew-1", "model": "claude-sonnet-5-5"})
                    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": f"Ack: {content}"}]}})
                    emit({"type": "result", "subtype": "success", "is_error": False})
                elif msg.get("type") == "control_request":
                    req_id = msg.get("request_id", "")
                    emit({"type": "control_response", "response": {"subtype": "success", "request_id": req_id}})
                    emit({"type": "result", "subtype": "error_during_execution", "is_error": False})
            """,
            log_file=received_log,
            extra_imports="time",
        )

        st_c, _, created = self.request(
            "POST", "/api/sessions", body={"worktree_id": self.wt_id, "agent_type": "claude"}
        )
        self.assertEqual(st_c, 201)
        sid = created["session"]["id"]
        ws = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws.recv_json(timeout=3.0)
            st_nf, _, b_nf = self.request(
                "POST",
                f"/api/sessions/{sid}/queue",
                body={"text": "stay queued while idle", "immediate_if_idle": False},
            )
            self.assertEqual(st_nf, 202)
            self.assertTrue(b_nf["queued"])
            time.sleep(0.2)
            self.assertFalse(received_log.exists())
            self.request("DELETE", f"/api/sessions/{sid}/queue/*")

            self.request("POST", f"/api/sessions/{sid}/messages", body={"text": "HOLD_PAUSE turn 1"})
            self.request("POST", f"/api/sessions/{sid}/queue", body={"text": "PAUSED_A_DO_NOT_RUN"})
            self.request("POST", f"/api/sessions/{sid}/interrupt", body={})
            self.drain_until(ws, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)

            st_new, _, b_new = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "NEW_MSG_B", "queue_if_busy": True},
            )
            self.assertEqual(st_new, 202)
            self.assertTrue(b_new["sent"])
            self.assertFalse(b_new["queued"])
            self.drain_until(
                ws,
                lambda m, _: m.get("type") == "message_added"
                and m.get("message", {}).get("role") == "assistant"
                and "NEW_MSG_B" in m.get("message", {}).get("content", ""),
                timeout=6.0,
            )
            self.drain_until(ws, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=5.0)
            time.sleep(0.25)

            seen = [json.loads(line)["content"] for line in received_log.read_text().splitlines() if line.strip()]
            self.assertEqual(seen, ["HOLD_PAUSE turn 1", "NEW_MSG_B"])
            _, _, snap = self.request("GET", f"/api/sessions/{sid}/messages")
            self.assertTrue(snap["queue"]["paused"])
            self.assertEqual([i["text"] for i in snap["queue"]["items"]], ["PAUSED_A_DO_NOT_RUN"])
            paused_id = snap["queue"]["items"][0]["id"]
            st_steer_paused, _, _ = self.request("POST", f"/api/sessions/{sid}/queue/{paused_id}/steer", body={})
            self.assertEqual(st_steer_paused, 409)
            time.sleep(0.25)
            _, _, snap_still_paused = self.request("GET", f"/api/sessions/{sid}/messages")
            self.assertTrue(snap_still_paused["queue"]["paused"])
            self.assertEqual([i["text"] for i in snap_still_paused["queue"]["items"]], ["PAUSED_A_DO_NOT_RUN"])
            seen_after_steer = [json.loads(line)["content"] for line in received_log.read_text().splitlines() if line.strip()]
            self.assertEqual(seen_after_steer, ["HOLD_PAUSE turn 1", "NEW_MSG_B"])
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_queue_setting_updates_validation_steer_order_and_terminate_safety(self) -> None:
        from orca_lite import git_service
        from orca_lite.models import ConflictError, SessionStatus, ValidationError

        write_claude_script(
            self.fake_bin,
            """
            for msg in iter_stdin():
                if msg.get("type") == "user":
                    content = str(msg.get("message", {}).get("content", ""))
                    if "HOLD_CFG" in content:
                        time.sleep(1.0)
                    emit({"type": "system", "subtype": "init", "session_id": "cl-cfg-1", "model": "claude-sonnet-5-5"})
                    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": f"Ack: {content}"}]}})
                    emit({"type": "result", "subtype": "success", "is_error": False})
            """,
            extra_imports="time",
        )

        st_c, _, created = self.request(
            "POST", "/api/sessions", body={"worktree_id": self.wt_id, "agent_type": "claude"}
        )
        self.assertEqual(st_c, 201)
        sid = created["session"]["id"]
        ws = RawWSClient(self.host, self.port, f"/ws/chat/{sid}?token={self.auth_token}")
        try:
            ws.recv_json(timeout=3.0)
            st_bad_bool, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "bad flag", "queue_if_busy": "false"},
            )
            self.assertEqual(st_bad_bool, 400)

            st_bad_repo_bool, _, _ = self.request(
                "POST",
                "/api/repos",
                body={"path": str(self.tmp_dir / "nope"), "init": "false"},
            )
            self.assertEqual(st_bad_repo_bool, 400)

            with self.assertRaises(ValidationError):
                git_service.init_repo("   ")

            self.request("POST", f"/api/sessions/{sid}/messages", body={"text": "HOLD_CFG first"})

            st_bad_ctl, _, _ = self.request(
                "POST", f"/api/sessions/{sid}/queue", body={"text": "/ctl   "}
            )
            self.assertEqual(st_bad_ctl, 400)

            st_bad_att, _, _ = self.request(
                "POST", f"/api/sessions/{sid}/queue", body={"text": "hi", "attachment_ids": ["nonexistent"]}
            )
            self.assertEqual(st_bad_att, 404)

            st_q_perm, _, b_q_perm = self.request(
                "POST",
                f"/api/sessions/{sid}/messages",
                body={"text": "switch to ro", "permission_mode": "read_only", "queue_if_busy": True},
            )
            self.assertEqual(st_q_perm, 202)
            self.assertTrue(b_q_perm["queued"])

            self.drain_until(
                ws,
                lambda m, _: m.get("type") == "message_added"
                and m.get("message", {}).get("role") == "assistant"
                and "switch to ro" in m.get("message", {}).get("content", ""),
                timeout=8.0,
            )
            self.drain_until(ws, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=5.0)
            _, _, snap_ro = self.request("GET", f"/api/sessions/{sid}/messages")
            self.assertEqual(snap_ro["session"]["permission_mode"], "read_only")

            live = self.app.chat_manager.get(sid)
            assert live is not None
            live._queue.enqueue("FIRST_ITEM")
            second = live._queue.enqueue("SECOND_ITEM")
            with self.assertRaises(ConflictError):
                live.steer_queued_message(second.id)
            time.sleep(0.15)
            self.drain_until(
                ws,
                lambda m, _: m.get("type") == "message_added"
                and m.get("message", {}).get("role") == "assistant"
                and "SECOND_ITEM" in m.get("message", {}).get("content", ""),
                timeout=8.0,
            )
            self.drain_until(ws, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=5.0)
            _, _, order_snap = self.request("GET", f"/api/sessions/{sid}/messages")
            user_texts = [m["content"] for m in order_snap["messages"] if m["role"] == "user"]
            self.assertLess(user_texts.index("FIRST_ITEM"), user_texts.index("SECOND_ITEM"))

            live._queue.enqueue("TERMINATE_NO_RESURRECT")
            live.terminate()
            self.assertEqual(live.status, SessionStatus.EXITED)
            self.assertEqual(live.queue_snapshot()["items"], [])
            with self.assertRaises(ConflictError):
                live.enqueue_message("dead session msg")
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")


if __name__ == "__main__":
    unittest.main()
