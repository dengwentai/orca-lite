from __future__ import annotations

import base64
import http.client
import json
import os
import socket
import struct
import threading
import time
import unittest
from typing import Dict, List, Optional
from unittest import mock

from orca_lite.app import OrcaApp
from orca_lite.models import ValidationError
from orca_lite.pty_manager import (
    BRACKETED_PASTE_END,
    BRACKETED_PASTE_START,
    _looks_like_needs_input,
    _trim_utf8_buffer,
    detect_agents,
    format_pty_input,
    resolve_command,
)
from orca_lite.server import OrcaHTTPServer
from orca_lite.websocket import WebSocketConnection

from tests.helpers import OrcaTestBase, RawWSClient, init_git_repo


class TestPtyWebSocket(OrcaTestBase):
    idle_threshold = 0.4

    def setUp(self) -> None:
        super().setUp()
        self.repo_dir = self.tmp_dir / "pty-repo"
        init_git_repo(self.repo_dir)
        _, _, reg = self.request("POST", "/api/repos", body={"path": str(self.repo_dir)})
        self.wt_id = reg["repo"]["worktrees"][0]["id"]

    def test_live_pty_ws_echo_resize_replay_events_and_terminate(self) -> None:
        ws_events = RawWSClient(self.host, self.port, f"/ws/events?token={self.auth_token}")
        self.assertEqual(ws_events.status_code, 101)
        try:
            ws_events.send_ping(b"orca-ping")
            op, pong_payload = ws_events.recv_frame(timeout=3.0)
            self.assertEqual(op, 0xA)
            self.assertEqual(pong_payload, b"orca-ping")

            status, _, created = self.request(
                "POST",
                "/api/sessions",
                body={
                    "worktree_id": self.wt_id,
                    "agent_type": "custom",
                    "command": "/bin/sh",
                    "title": "Test Shell",
                    "cols": 80,
                    "rows": 24,
                },
            )
            self.assertEqual(status, 201)
            sid = created["session"]["id"]

            ws_sess = RawWSClient(self.host, self.port, f"/ws/sessions/{sid}?token={self.auth_token}")
            self.assertEqual(ws_sess.status_code, 101)
            try:
                payload_bytes = json.dumps({"type": "input", "data": "echo ORCA_PTY_OK\n"}).encode("utf-8")
                mid = len(payload_bytes) // 2
                ws_sess.send_frame(0x1, payload_bytes[:mid], fin=False)
                ws_sess.send_frame(0x0, payload_bytes[mid:], fin=True)

                out = self.collect_output_until(ws_sess, "ORCA_PTY_OK", timeout=5.0)
                self.assertIn("ORCA_PTY_OK", out)

                ws_sess.send_json({"type": "resize", "cols": 92, "rows": 31})
                time.sleep(0.1)
                ws_sess.send_json({"type": "input", "data": "stty size\n"})
                size_out = self.collect_output_until(ws_sess, "31 92", timeout=5.0)
                self.assertIn("31 92", size_out)

                seen_statuses: List[str] = []
                event_deadline = time.monotonic() + 3.0
                while time.monotonic() < event_deadline:
                    remaining = max(0.05, min(0.5, event_deadline - time.monotonic()))
                    try:
                        ev = ws_events.recv_json(timeout=remaining)
                    except socket.timeout:
                        continue
                    if ev.get("type") == "session_status" and ev.get("session_id") == sid:
                        seen_statuses.append(ev["status"])
                        if ev["status"] in ("needs_input", "idle"):
                            break
                self.assertTrue(
                    any(s in ("needs_input", "idle") for s in seen_statuses),
                    f"Expected quiet transition on /ws/events, saw {seen_statuses}",
                )

                ws_replay = RawWSClient(self.host, self.port, f"/ws/sessions/{sid}?token={self.auth_token}")
                self.assertEqual(ws_replay.status_code, 101)
                try:
                    replay_out = self.collect_output_until(ws_replay, "ORCA_PTY_OK", timeout=3.0)
                    self.assertIn("ORCA_PTY_OK", replay_out)
                finally:
                    ws_replay.close()

                del_status, _, del_body = self.request("DELETE", f"/api/sessions/{sid}")
                self.assertEqual(del_status, 200)
                self.assertTrue(del_body["ok"])

                exited_on_session = False
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    try:
                        msg = ws_sess.recv_json(timeout=0.5)
                    except (socket.timeout, EOFError):
                        break
                    if msg.get("type") == "status" and msg.get("status") == "exited":
                        exited_on_session = True
                        break
                self.assertTrue(exited_on_session, "Expected exited status on session WebSocket")

                exited_on_events = False
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    try:
                        ev = ws_events.recv_json(timeout=0.5)
                    except (socket.timeout, EOFError):
                        break
                    if (
                        ev.get("type") == "session_status"
                        and ev.get("session_id") == sid
                        and ev.get("status") == "exited"
                    ):
                        exited_on_events = True
                        break
                self.assertTrue(exited_on_events, "Expected exited session_status on /ws/events")
            finally:
                ws_sess.close()
        finally:
            ws_events.close()

    def test_direct_input_to_live_pty_and_notes_removed(self) -> None:
        status, _, _ = self.request("GET", f"/api/worktrees/{self.wt_id}/notes")
        self.assertEqual(status, 404)
        status, _, _ = self.request(
            "POST",
            f"/api/worktrees/{self.wt_id}/notes",
            body={
                "file_path": "app.py",
                "line_number": 2,
                "side": "new",
                "body": "Removed feature",
            },
        )
        self.assertEqual(status, 404)

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={
                "worktree_id": self.wt_id,
                "agent_type": "custom",
                "command": "/bin/cat",
                "title": "Echo Sink",
            },
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        ws = RawWSClient(self.host, self.port, f"/ws/sessions/{sid}?token={self.auth_token}")
        self.assertEqual(ws.status_code, 101)
        try:
            status, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid}/input",
                body={"text": "DIRECT_INPUT_CHECK", "submit": True},
            )
            self.assertEqual(status, 200)
            direct_out = self.collect_output_until(ws, "DIRECT_INPUT_CHECK", timeout=5.0)
            self.assertIn("DIRECT_INPUT_CHECK", direct_out)
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_status_machine_needs_input_vs_idle_and_large_ws_frame(self) -> None:
        ws_events = RawWSClient(self.host, self.port, f"/ws/events?token={self.auth_token}")
        self.assertEqual(ws_events.status_code, 101)
        sid_idle = ""
        sid_prompt = ""
        try:
            _, _, s1 = self.request(
                "POST",
                "/api/sessions",
                body={
                    "worktree_id": self.wt_id,
                    "agent_type": "custom",
                    "command": "/usr/bin/python3 -c 'import time; print(\"quiet line\", flush=True); time.sleep(5)'",
                    "title": "Idle Worker",
                },
            )
            sid_idle = s1["session"]["id"]

            _, _, s2 = self.request(
                "POST",
                "/api/sessions",
                body={
                    "worktree_id": self.wt_id,
                    "agent_type": "custom",
                    "command": "/usr/bin/python3 -c 'import sys, time; print(\"Allow edit? [Y/n]\", flush=True); sys.stdin.readline(); time.sleep(5)'",
                    "title": "Prompt Worker",
                },
            )
            sid_prompt = s2["session"]["id"]

            final_by_sid: Dict[str, str] = {}
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and (
                final_by_sid.get(sid_idle) != "idle" or final_by_sid.get(sid_prompt) != "needs_input"
            ):
                remaining = max(0.05, min(0.5, deadline - time.monotonic()))
                try:
                    ev = ws_events.recv_json(timeout=remaining)
                except socket.timeout:
                    continue
                if ev.get("type") == "session_status":
                    final_by_sid[ev["session_id"]] = ev["status"]

            self.assertEqual(final_by_sid.get(sid_idle), "idle")
            self.assertEqual(final_by_sid.get(sid_prompt), "needs_input")

            ws_prompt = RawWSClient(self.host, self.port, f"/ws/sessions/{sid_prompt}?token={self.auth_token}")
            self.assertEqual(ws_prompt.status_code, 101)
            try:
                long_line = "Y" * 200 + "\n"
                ws_prompt.send_json({"type": "input", "data": long_line})
                out = self.collect_output_until(ws_prompt, "Y" * 50, timeout=3.0)
                self.assertIn("Y" * 50, out)
            finally:
                ws_prompt.close()
        finally:
            ws_events.close()
            if sid_idle:
                self.request("DELETE", f"/api/sessions/{sid_idle}")
            if sid_prompt:
                self.request("DELETE", f"/api/sessions/{sid_prompt}")

    def test_shell_session_never_enters_needs_input(self) -> None:
        self.assertFalse(_looks_like_needs_input(b"user@host:~/repo$ "))
        self.assertFalse(_looks_like_needs_input(b"yanfu@mac % "))
        self.assertFalse(_looks_like_needs_input(b"\xe2\x9d\xaf "))
        self.assertTrue(_looks_like_needs_input(b"Allow edit? [Y/n] "))
        self.assertTrue(_looks_like_needs_input(b"Password: "))

        ws_events = RawWSClient(self.host, self.port, f"/ws/events?token={self.auth_token}")
        self.assertEqual(ws_events.status_code, 101)
        sid_shell = ""
        try:
            st, _, created = self.request(
                "POST",
                "/api/sessions",
                body={
                    "worktree_id": self.wt_id,
                    "agent_type": "shell",
                    "command": "/usr/bin/python3 -c 'import time; print(\"user@host$ Continue? [Y/n] \", end=\"\", flush=True); time.sleep(5)'",
                    "title": "Idle Shell",
                },
            )
            self.assertEqual(st, 201)
            sid_shell = created["session"]["id"]

            self.assertEqual(created["session"]["status"], "idle")

            ws_shell = RawWSClient(self.host, self.port, f"/ws/sessions/{sid_shell}?token={self.auth_token}")
            self.assertEqual(ws_shell.status_code, 101)
            try:
                out = self.collect_output_until(ws_shell, "Continue? [Y/n]", timeout=3.0)
                self.assertIn("Continue? [Y/n]", out)
            finally:
                ws_shell.close()

            statuses: List[str] = []
            deadline = time.monotonic() + 0.85
            while time.monotonic() < deadline:
                remaining = max(0.05, min(0.25, deadline - time.monotonic()))
                try:
                    ev = ws_events.recv_json(timeout=remaining)
                except socket.timeout:
                    continue
                if ev.get("type") == "session_status" and ev.get("session_id") == sid_shell:
                    statuses.append(ev["status"])

            self.assertNotIn("running", statuses)
            self.assertNotIn("needs_input", statuses)
            _, _, repos_after = self.request("GET", "/api/repos")
            shell_sess = next(
                s
                for r in repos_after["repos"]
                for w in r["worktrees"]
                for s in w["sessions"]
                if s["id"] == sid_shell
            )
            self.assertEqual(shell_sess["status"], "idle")
        finally:
            ws_events.close()
            if sid_shell:
                self.request("DELETE", f"/api/sessions/{sid_shell}")

    def test_shell_pty_does_not_receive_orca_ctl_env_and_url_normalization(self) -> None:
        self.app.set_server_url("0.0.0.0", self.port)
        self.assertEqual(self.app.server_url, f"http://127.0.0.1:{self.port}")
        self.app.set_server_url("::", self.port)
        self.assertEqual(self.app.server_url, f"http://127.0.0.1:{self.port}")
        self.app.set_server_url("", self.port)
        self.assertEqual(self.app.server_url, f"http://127.0.0.1:{self.port}")
        self.app.set_server_url(self.host, self.port)

        ctrl_no_parent = self.app.build_agent_control_env("s1", "w1")
        self.assertEqual(ctrl_no_parent.get("ORCA_LITE_URL"), f"http://{self.host}:{self.port}")
        self.assertNotIn("ORCA_LITE_PARENT_SESSION_ID", ctrl_no_parent)
        ctrl_with_parent = self.app.build_agent_control_env("s1", "w1", "parent-99")
        self.assertEqual(ctrl_with_parent.get("ORCA_LITE_PARENT_SESSION_ID"), "parent-99")

        with mock.patch("orca_lite.git_service.get_dirty_count", side_effect=AssertionError("should not run")) as mock_dirty:
            st_fast, _, fast_repos = self.request("GET", "/api/repos?include_git_status=false")
            self.assertEqual(st_fast, 200)
            self.assertEqual(len(fast_repos["repos"]), 1)
            self.assertEqual(fast_repos["repos"][0]["worktrees"][0]["dirty_count"], 0)
            mock_dirty.assert_not_called()

        with mock.patch("orca_lite.git_service.get_dirty_count", return_value=3) as mock_dirty_full:
            st_full, _, full_repos = self.request("GET", "/api/repos")
            self.assertEqual(st_full, 200)
            self.assertEqual(full_repos["repos"][0]["worktrees"][0]["dirty_count"], 3)
            self.assertGreaterEqual(mock_dirty_full.call_count, 1)

        st, _, created = self.request(
            "POST",
            "/api/sessions",
            body={
                "worktree_id": self.wt_id,
                "agent_type": "custom",
                "command": "/bin/sh",
                "title": "Ctl Shell",
            },
        )
        self.assertEqual(st, 201)
        sid = created["session"]["id"]
        self.assertNotIn("orca_ctl_enabled", created["session"])
        self.assertNotIn("ORCA_LITE_TOKEN", created["session"]["env_overrides_json"])
        ws = RawWSClient(self.host, self.port, f"/ws/sessions/{sid}?token={self.auth_token}")
        try:
            ws.send_json(
                {
                    "type": "input",
                    "data": "printf 'URL=[%s] SID=[%s] TOK=[%s] %s%s\\n' \"$ORCA_LITE_URL\" \"$ORCA_LITE_SESSION_ID\" \"$ORCA_LITE_TOKEN\" \"PTY_\" \"DONE\"\n",
                }
            )
            out = self.collect_output_until(ws, "PTY_DONE", timeout=5.0)
            self.assertIn("URL=[] SID=[] TOK=[] PTY_DONE", out)
            ws.send_json({"type": "input", "data": "exit\n"})
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_ws_idle_survives_io_timeout_and_close_does_not_deadlock(self) -> None:
        s1, s2 = socket.socketpair()
        try:
            with s1.makefile("rb") as rfile:
                ws = WebSocketConnection(s1, rfile, io_timeout=0.1)
            received: List[Optional[str]] = []

            def reader() -> None:
                received.append(ws.recv_message())

            t = threading.Thread(target=reader, daemon=True)
            t.start()
            time.sleep(0.32)
            mask = b"\x11\x22\x33\x44"
            msg_bytes = b"alive-after-idle"
            masked = bytes(b ^ mask[i & 3] for i, b in enumerate(msg_bytes))
            s2.sendall(struct.pack("!BB", 0x81, 0x80 | len(msg_bytes)) + mask + masked)
            t.join(timeout=2.0)
            self.assertEqual(received, ["alive-after-idle"])
            ws.close(1000)
        finally:
            try:
                s1.close()
            except OSError:
                pass
            try:
                s2.close()
            except OSError:
                pass

        s3, s4 = socket.socketpair()
        try:
            ws2 = WebSocketConnection(s3, None, io_timeout=5.0)
            s3.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            s4.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            send_started = threading.Event()
            send_result: List[bool] = []

            def stalled_sender() -> None:
                send_started.set()
                send_result.append(ws2.send_text("X" * (2 * 1024 * 1024)))

            sender_thread = threading.Thread(target=stalled_sender, daemon=True)
            sender_thread.start()
            send_started.wait(timeout=1.0)
            time.sleep(0.1)

            start = time.monotonic()
            ws2.close(1001)
            elapsed = time.monotonic() - start
            sender_thread.join(timeout=2.0)

            self.assertLess(elapsed, 1.5)
            self.assertFalse(sender_thread.is_alive())
            self.assertEqual(send_result, [False])
        finally:
            try:
                s3.close()
            except OSError:
                pass
            try:
                s4.close()
            except OSError:
                pass

    def test_utf8_boundary_safe_scrollback_trim(self) -> None:
        text = "€🚀中A" * 50
        raw = text.encode("utf-8")
        for limit in range(4, 30):
            buf = bytearray(raw)
            _trim_utf8_buffer(buf, limit)
            self.assertLessEqual(len(buf), limit)
            decoded = bytes(buf).decode("utf-8")
            self.assertTrue(text.endswith(decoded))

    def test_post_session_db_failure_cleans_up_pty(self) -> None:
        with mock.patch.object(self.app.store, "create_session", side_effect=RuntimeError("db failure")):
            status, _, _ = self.request(
                "POST",
                "/api/sessions",
                body={
                    "worktree_id": self.wt_id,
                    "agent_type": "custom",
                    "command": "/bin/sh",
                },
            )
        self.assertEqual(status, 500)
        self.assertEqual(len(self.app.pty_manager._sessions), 0)

    def test_pty_subscribe_ordering_and_no_stale_status_over_exited(self) -> None:
        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={
                "worktree_id": self.wt_id,
                "agent_type": "custom",
                "command": "/usr/bin/python3 -c 'import time\nfor i in range(1, 25):\n    print(f\"SEQ_{i:02d}\", flush=True)\n    time.sleep(0.02)\n'",
            },
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        time.sleep(0.15)
        ws = RawWSClient(self.host, self.port, f"/ws/sessions/{sid}?token={self.auth_token}")
        self.assertEqual(ws.status_code, 101)
        try:
            chunks: List[str] = []
            statuses: List[str] = []
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                try:
                    msg = ws.recv_json(timeout=0.5)
                except (socket.timeout, EOFError):
                    break
                if msg.get("type") == "output":
                    chunks.append(base64.b64decode(msg["data"]).decode("utf-8", errors="replace"))
                elif msg.get("type") == "status":
                    statuses.append(msg["status"])
                    if msg["status"] == "exited":
                        break
            combined = "".join(chunks)
            positions = [combined.index(f"SEQ_{i:02d}") for i in range(1, 25)]
            self.assertEqual(positions, sorted(positions))
            self.assertTrue(statuses)
            self.assertEqual(statuses[-1], "exited")
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_pty_reaps_stubborn_child_and_closes_ws_on_shutdown(self) -> None:
        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={
                "worktree_id": self.wt_id,
                "agent_type": "custom",
                "command": "/usr/bin/python3 -c 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(\"READY\", flush=True); time.sleep(30)'",
            },
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]
        live = self.app.pty_manager.get(sid)
        assert live is not None
        pid = live.pid

        ws = RawWSClient(self.host, self.port, f"/ws/sessions/{sid}?token={self.auth_token}")
        try:
            out = self.collect_output_until(ws, "READY", timeout=4.0)
            self.assertIn("READY", out)

            self.app.pty_manager.terminate_session(sid, kill_tmux=True)
            with self.assertRaises(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)

            closed_cleanly = False
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                try:
                    op, _ = ws.recv_frame(timeout=0.5)
                    if op == 0x8:
                        closed_cleanly = True
                        break
                except (EOFError, OSError):
                    closed_cleanly = True
                    break
            self.assertTrue(closed_cleanly)
        finally:
            ws.close()

    def test_direct_input_cr_submit_and_multiline_bracketed_paste(self) -> None:
        self.assertEqual(format_pty_input("ls -la", submit=True), "ls -la\r")
        self.assertEqual(format_pty_input("ls -la\n", submit=True), "ls -la\r")
        self.assertEqual(
            format_pty_input("line1\nline2", submit=True),
            f"{BRACKETED_PASTE_START}line1\nline2{BRACKETED_PASTE_END}\r",
        )
        self.assertEqual(
            format_pty_input("line1\r\nline2", submit=False),
            f"{BRACKETED_PASTE_START}line1\nline2{BRACKETED_PASTE_END}",
        )
        self.assertEqual(format_pty_input("plain", submit=False), "plain")

        reader_script = self.tmp_dir / "raw_reader.py"
        reader_script.write_text(
            "import os, sys, tty, termios\n"
            "fd = sys.stdin.fileno()\n"
            "old = termios.tcgetattr(fd)\n"
            "tty.setraw(fd)\n"
            "try:\n"
            "    os.write(1, b'RAW_READY\\r\\n')\n"
            "    while True:\n"
            "        data = os.read(fd, 4096)\n"
            "        if not data:\n"
            "            break\n"
            "        os.write(1, ('GOT:' + repr(data) + '\\r\\n').encode('ascii'))\n"
            "finally:\n"
            "    termios.tcsetattr(fd, termios.TCSADRAIN, old)\n",
            encoding="utf-8",
        )

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={
                "worktree_id": self.wt_id,
                "agent_type": "custom",
                "command": f"/usr/bin/python3 {reader_script}",
            },
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        ws = RawWSClient(self.host, self.port, f"/ws/sessions/{sid}?token={self.auth_token}")
        try:
            self.assertIn("RAW_READY", self.collect_output_until(ws, "RAW_READY", timeout=4.0))

            status, _, _ = self.request(
                "POST", f"/api/sessions/{sid}/input", body={"text": "run_me", "submit": True}
            )
            self.assertEqual(status, 200)
            out1 = self.collect_output_until(ws, "b'run_me\\r'", timeout=4.0)
            self.assertIn("b'run_me\\r'", out1)

            status, _, _ = self.request(
                "POST", f"/api/sessions/{sid}/input", body={"text": "alpha\nbeta", "submit": False}
            )
            self.assertEqual(status, 200)
            expected_unsubmitted = repr(f"{BRACKETED_PASTE_START}alpha\nbeta{BRACKETED_PASTE_END}".encode("utf-8"))
            out2 = self.collect_output_until(ws, expected_unsubmitted, timeout=4.0)
            self.assertIn(expected_unsubmitted, out2)

            status, _, _ = self.request(
                "POST", f"/api/sessions/{sid}/input", body={"text": "one\ntwo", "submit": True}
            )
            self.assertEqual(status, 200)
            expected_submitted = repr(f"{BRACKETED_PASTE_START}one\ntwo{BRACKETED_PASTE_END}\r".encode("utf-8"))
            out3 = self.collect_output_until(ws, expected_submitted, timeout=4.0)
            self.assertIn(expected_submitted, out3)
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_ws_resize_rejects_booleans_and_accepts_integers(self) -> None:
        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={
                "worktree_id": self.wt_id,
                "agent_type": "custom",
                "command": "/bin/sh",
                "cols": 84,
                "rows": 26,
            },
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        ws = RawWSClient(self.host, self.port, f"/ws/sessions/{sid}?token={self.auth_token}")
        try:
            ws.send_json({"type": "resize", "cols": True, "rows": False})
            time.sleep(0.1)
            ws.send_json({"type": "input", "data": "stty size\r"})
            out_unchanged = self.collect_output_until(ws, "26 84", timeout=4.0)
            self.assertIn("26 84", out_unchanged)
            if "$" not in out_unchanged.split("26 84", 1)[1]:
                self.collect_output_until(ws, "$", timeout=2.0)

            ws.send_json({"type": "resize", "cols": 100, "rows": 33})
            time.sleep(0.1)
            ws.send_json({"type": "input", "data": "stty size\r"})
            out_changed = self.collect_output_until(ws, "33 100", timeout=4.0)
            self.assertIn("33 100", out_changed)
            ws.send_json({"type": "input", "data": "exit\r"})
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_tmux_reporting_nested_strip_reattach_and_orphan_kill(self) -> None:
        fake_bin = self.tmp_dir / "fake_bin"
        fake_bin.mkdir()
        state_file = self.tmp_dir / "tmux_state.json"
        log_file = self.tmp_dir / "tmux_calls.log"
        fake_tmux = fake_bin / "tmux"
        fake_tmux.write_text(
            "#!/usr/bin/python3\n"
            "import json, os, sys, time\n"
            f"STATE = {str(state_file)!r}\n"
            f"LOG = {str(log_file)!r}\n"
            "def load():\n"
            "    try:\n"
            "        return set(json.load(open(STATE)))\n"
            "    except Exception:\n"
            "        return set()\n"
            "def save(s):\n"
            "    json.dump(sorted(s), open(STATE, 'w'))\n"
            "args = sys.argv[1:]\n"
            "with open(LOG, 'a') as fh:\n"
            "    fh.write(json.dumps({'args': args, 'TMUX': os.environ.get('TMUX'), 'TMUX_PANE': os.environ.get('TMUX_PANE')}) + '\\n')\n"
            "if not args:\n"
            "    sys.exit(1)\n"
            "cmd = args[0]\n"
            "if cmd == 'new-session':\n"
            "    name = args[args.index('-s') + 1]\n"
            "    s = load(); s.add(name); save(s)\n"
            "    print('TMUX_NEW_' + name, flush=True)\n"
            "    time.sleep(30)\n"
            "elif cmd == 'has-session':\n"
            "    name = args[args.index('-t') + 1]\n"
            "    sys.exit(0 if name in load() else 1)\n"
            "elif cmd == 'attach-session':\n"
            "    name = args[args.index('-t') + 1]\n"
            "    if name not in load():\n"
            "        sys.exit(1)\n"
            "    print('REATTACHED_' + name, flush=True)\n"
            "    time.sleep(30)\n"
            "elif cmd == 'kill-session':\n"
            "    name = args[args.index('-t') + 1]\n"
            "    s = load()\n"
            "    if name in s:\n"
            "        s.remove(name); save(s); sys.exit(0)\n"
            "    sys.exit(1)\n",
            encoding="utf-8",
        )
        os.chmod(fake_tmux, 0o755)

        old_env = os.environ.copy()
        app_disabled: Optional[OrcaApp] = None
        app_enabled: Optional[OrcaApp] = None
        srv_enabled: Optional[OrcaHTTPServer] = None
        app_restarted: Optional[OrcaApp] = None
        srv_restarted: Optional[OrcaHTTPServer] = None
        try:
            os.environ["PATH"] = f"{fake_bin}:{old_env.get('PATH', '')}"
            os.environ["TMUX"] = "/tmp/tmux-1000/default,123,0"
            os.environ["TMUX_PANE"] = "%1"

            db_disabled = str(self.tmp_dir / "no_tmux.db")
            app_disabled = OrcaApp(
                db_path=db_disabled,
                static_dir=str(self.static_dir),
                auth_token="tok",
                use_tmux=False,
                quiet=True,
            )
            srv_disabled = OrcaHTTPServer(("127.0.0.1", 0), app_disabled)
            t_dis = threading.Thread(target=srv_disabled.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            t_dis.start()
            try:
                dh, dp = srv_disabled.server_address[:2]
                conn = http.client.HTTPConnection(dh, dp, timeout=5)
                conn.request("GET", "/api/health", headers={"X-Orca-Token": "tok"})
                resp = conn.getresponse()
                health_dis = json.loads(resp.read().decode("utf-8"))
                conn.close()
                self.assertEqual(resp.status, 200)
                self.assertFalse(health_dis["tmux_available"])
            finally:
                srv_disabled.shutdown()
                srv_disabled.server_close()
                t_dis.join(timeout=2.0)

            db_tmux = str(self.tmp_dir / "with_tmux.db")
            app_enabled = OrcaApp(
                db_path=db_tmux,
                static_dir=str(self.static_dir),
                auth_token="tok",
                use_tmux=True,
                quiet=True,
            )
            srv_enabled = OrcaHTTPServer(("127.0.0.1", 0), app_enabled)
            eh, ep = srv_enabled.server_address[:2]
            t_en = threading.Thread(target=srv_enabled.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            t_en.start()

            conn = http.client.HTTPConnection(eh, ep, timeout=5)
            conn.request("GET", "/api/health", headers={"X-Orca-Token": "tok"})
            health_en = json.loads(conn.getresponse().read().decode("utf-8"))
            conn.close()
            self.assertTrue(health_en["tmux_available"])

            repo = app_enabled.store.upsert_repo("demo", str(self.repo_dir), "main")
            wt = app_enabled.store.create_worktree_record(repo.id, "main", str(self.repo_dir), "main", is_main=True)
            live = app_enabled.pty_manager.create_session(
                worktree_id=wt.id,
                cwd=wt.path,
                agent_type="custom",
                command_override="/bin/sh",
            )
            app_enabled.store.create_session(live.record)
            sid = live.record.id
            tmux_name = live.record.tmux_session
            assert tmux_name is not None

            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not state_file.exists():
                time.sleep(0.05)

            srv_enabled.shutdown()
            srv_enabled.server_close()
            app_enabled.close()
            t_en.join(timeout=2.0)
            srv_enabled = None
            app_enabled = None

            calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
            new_calls = [c for c in calls if c["args"] and c["args"][0] == "new-session"]
            self.assertTrue(new_calls)
            self.assertIsNone(new_calls[0]["TMUX"])
            self.assertIsNone(new_calls[0]["TMUX_PANE"])

            app_restarted = OrcaApp(
                db_path=db_tmux,
                static_dir=str(self.static_dir),
                auth_token="tok",
                use_tmux=True,
                quiet=True,
            )
            srv_restarted = OrcaHTTPServer(("127.0.0.1", 0), app_restarted)
            rh, rp = srv_restarted.server_address[:2]
            t_res = threading.Thread(target=srv_restarted.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            t_res.start()

            ws = RawWSClient(rh, rp, f"/ws/sessions/{sid}?token=tok")
            self.assertEqual(ws.status_code, 101)
            try:
                out = self.collect_output_until(ws, f"REATTACHED_{tmux_name}", timeout=4.0)
                self.assertIn(f"REATTACHED_{tmux_name}", out)
            finally:
                ws.close()

            srv_restarted.shutdown()
            srv_restarted.server_close()
            app_restarted.close()
            t_res.join(timeout=2.0)
            srv_restarted = None
            app_restarted = None

            app_orphan = OrcaApp(
                db_path=db_tmux,
                static_dir=str(self.static_dir),
                auth_token="tok",
                use_tmux=True,
                quiet=True,
            )
            srv_orphan = OrcaHTTPServer(("127.0.0.1", 0), app_orphan)
            oh, op = srv_orphan.server_address[:2]
            t_orp = threading.Thread(target=srv_orphan.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            t_orp.start()
            try:
                self.assertIsNone(app_orphan.pty_manager.get(sid))
                conn = http.client.HTTPConnection(oh, op, timeout=5)
                conn.request("DELETE", f"/api/sessions/{sid}?kill_tmux=true", headers={"X-Orca-Token": "tok"})
                resp = conn.getresponse()
                resp.read()
                conn.close()
                self.assertEqual(resp.status, 200)
                self.assertFalse(app_orphan.pty_manager.has_tmux_session(tmux_name))
            finally:
                srv_orphan.shutdown()
                srv_orphan.server_close()
                app_orphan.close()
                t_orp.join(timeout=2.0)
        finally:
            if srv_enabled is not None:
                srv_enabled.shutdown()
                srv_enabled.server_close()
            if app_enabled is not None:
                app_enabled.close()
            if srv_restarted is not None:
                srv_restarted.shutdown()
                srv_restarted.server_close()
            if app_restarted is not None:
                app_restarted.close()
            if app_disabled is not None:
                app_disabled.close()
            os.environ.clear()
            os.environ.update(old_env)

    def test_detect_agents_and_pty_resolve_command_boundaries(self) -> None:
        ids = [a.id for a in detect_agents()]
        self.assertEqual(ids, ["claude", "codex", "shell"])
        self.assertNotIn("opencode", ids)

        for blocked in ("claude", "codex"):
            with self.assertRaises(ValidationError) as ctx:
                resolve_command(blocked)
            self.assertIn("Chat mode", str(ctx.exception))

        with self.assertRaises(ValidationError):
            resolve_command("opencode")

        self.assertTrue(resolve_command("shell"))
        self.assertEqual(resolve_command("custom", "/bin/sh"), ["/bin/sh"])


if __name__ == "__main__":
    unittest.main()
