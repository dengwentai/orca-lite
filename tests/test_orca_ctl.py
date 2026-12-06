from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time
import unittest
from typing import List, Optional
from unittest import mock

from orca_lite.chat.codex_exec import CodexExecAdapter
from orca_lite.chat.common import build_orca_ctl_pointer, orca_ctl_skill_path
from orca_lite.store import Store

from tests.fake_clis import create_simple_claude, write_claude_script, write_codex_script
from tests.helpers import ChatTestBase, RawWSClient, create_legacy_v1_db, init_git_repo, write_executable


class TestOrcaCtl(ChatTestBase):
    def test_default_full_permission_orca_ctl_always_on_and_fork_isolation(self) -> None:
        claude_log = self.tmp_dir / "ctl_claude.jsonl"
        write_claude_script(
            self.fake_bin,
            """
            if "--include-partial-messages" not in args:
                sys.exit(0)
            record({
                "kind": "spawn",
                "argv": args,
                "ORCA_LITE_URL": os.environ.get("ORCA_LITE_URL"),
                "ORCA_LITE_SESSION_ID": os.environ.get("ORCA_LITE_SESSION_ID"),
                "ORCA_LITE_WORKTREE_ID": os.environ.get("ORCA_LITE_WORKTREE_ID"),
                "ORCA_LITE_TOKEN": os.environ.get("ORCA_LITE_TOKEN"),
                "PATH": os.environ.get("PATH", ""),
            })
            sid = "cl_ctl_sess_1"
            if "--fork-session" in args:
                sid = "cl_ctl_fork_1"
            elif "--resume" in args:
                idx = args.index("--resume")
                if idx + 1 < len(args):
                    sid = args[idx + 1]
            emit({"type": "system", "subtype": "init", "session_id": sid, "model": "claude-sonnet-4-6"})
            turn = 0
            for msg in iter_stdin():
                if msg.get("type") == "user":
                    turn += 1
                    emit({"type": "assistant", "uuid": f"u_{sid}_{turn}", "message": {"content": [{"type": "text", "text": f"ok {turn}"}]}})
                    emit({"type": "result", "session_id": sid, "is_error": False})
            """,
            log_file=claude_log,
        )

        codex_log = self.tmp_dir / "ctl_codex.jsonl"
        write_codex_script(
            self.fake_bin,
            """
            tid = "thr_ctl_1"
            spawn_logged = False
            for msg in iter_stdin():
                method = msg.get("method")
                rpc_id = msg.get("id")
                if method == "model/list":
                    rpc_ok(rpc_id, {"data": []})
                elif method in ("thread/start", "thread/resume"):
                    if not spawn_logged:
                        spawn_logged = True
                        record({
                            "kind": "spawn",
                            "ORCA_LITE_URL": os.environ.get("ORCA_LITE_URL"),
                            "ORCA_LITE_SESSION_ID": os.environ.get("ORCA_LITE_SESSION_ID"),
                            "ORCA_LITE_WORKTREE_ID": os.environ.get("ORCA_LITE_WORKTREE_ID"),
                            "ORCA_LITE_TOKEN": os.environ.get("ORCA_LITE_TOKEN"),
                            "PATH": os.environ.get("PATH", ""),
                        })
                    record({"kind": method, "params": msg.get("params") or {}})
                    rpc_ok(rpc_id, {"thread": {"id": tid, "model": "gpt-5.4"}})
                elif method == "initialize":
                    rpc_ok(rpc_id, {"serverInfo": {"name": "codex"}})
                elif method == "turn/start":
                    rpc_ok(rpc_id, {"turn": {"id": "turn_ctl_1"}})
                    rpc_ev("turn/started", {"threadId": tid, "turn": {"id": "turn_ctl_1"}})
                    rpc_ev("item/completed", {"threadId": tid, "item": {"id": "am_1", "type": "agentMessage", "text": "done"}})
                    rpc_ev("turn/completed", {"threadId": tid, "turn": {"id": "turn_ctl_1", "status": "completed"}})
            """,
            log_file=codex_log,
        )

        os.environ["ORCA_LITE_URL"] = "http://leaked.invalid:1"
        os.environ["ORCA_LITE_TOKEN"] = "leaked-token"

        st_h1, _, health1 = self.request("GET", "/api/health")
        self.assertEqual(st_h1, 200)
        self.assertNotIn("settings", health1)

        st_patch, _, _ = self.request("PATCH", "/api/settings", body={"orca_ctl_enabled": False})
        self.assertEqual(st_patch, 404)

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
        ws_cl = RawWSClient(self.host, self.port, f"/ws/chat/{cl_sid}?token={self.auth_token}")
        fork_sid = ""
        try:
            ws_cl.recv_json(timeout=3.0)
            st_m1, _, _ = self.request("POST", f"/api/sessions/{cl_sid}/messages", body={"text": "Turn 1"})
            self.assertEqual(st_m1, 202)
            self.drain_until(ws_cl, lambda m, _: m.get("type") == "status" and m.get("status") == "idle", timeout=6.0)

            st_fork, _, fork_body = self.request("POST", f"/api/sessions/{cl_sid}/fork", body={})
            self.assertEqual(st_fork, 201)
            fork_sess = fork_body["session"]
            fork_sid = fork_sess["id"]
            self.assertNotIn("orca_ctl_enabled", fork_sess)
            self.assertEqual(fork_sess["parent_session_id"], "")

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
            self.assertEqual(len(cl_spawns), 2)
            self.assertIn("--dangerously-skip-permissions", cl_spawns[0]["argv"])
            self.assertIn("--append-system-prompt", cl_spawns[0]["argv"])
            hint_idx = cl_spawns[0]["argv"].index("--append-system-prompt")
            self.assertEqual(cl_spawns[0]["argv"][hint_idx + 1], build_orca_ctl_pointer())
            self.assertEqual(cl_spawns[0]["ORCA_LITE_URL"], expected_url)
            self.assertEqual(cl_spawns[0]["ORCA_LITE_SESSION_ID"], cl_sid)
            self.assertEqual(cl_spawns[0]["ORCA_LITE_WORKTREE_ID"], self.wt_id)
            self.assertEqual(cl_spawns[0]["ORCA_LITE_TOKEN"], self.auth_token)
            self.assertIn(bin_dir, cl_spawns[0]["PATH"].split(os.pathsep))

            self.assertIn("--append-system-prompt", cl_spawns[1]["argv"])
            self.assertEqual(cl_spawns[1]["ORCA_LITE_URL"], expected_url)
            self.assertEqual(cl_spawns[1]["ORCA_LITE_SESSION_ID"], fork_sid)
        finally:
            ws_cl.close()
            self.request("DELETE", f"/api/sessions/{cl_sid}")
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
            self.assertEqual(start_cfg["shell_environment_policy.set.ORCA_LITE_URL"], expected_url)
            self.assertEqual(start_cfg["shell_environment_policy.set.ORCA_LITE_SESSION_ID"], cx_sid)
            self.assertEqual(start_cfg["shell_environment_policy.set.ORCA_LITE_WORKTREE_ID"], self.wt_id)
            self.assertEqual(start_cfg["shell_environment_policy.set.ORCA_LITE_TOKEN"], self.auth_token)
            self.assertIn(bin_dir, start_cfg["shell_environment_policy.set.PATH"].split(os.pathsep))

            resume_params = cx_resumes[0]["params"]
            self.assertEqual(resume_params["developerInstructions"], build_orca_ctl_pointer())
            self.assertEqual(resume_params["config"]["shell_environment_policy.set.ORCA_LITE_URL"], expected_url)
            self.assertEqual(cx_spawns[1]["ORCA_LITE_URL"], expected_url)
            self.assertEqual(cx_spawns[1]["ORCA_LITE_TOKEN"], self.auth_token)
        finally:
            ws_cx.close()
            self.request("DELETE", f"/api/sessions/{cx_sid}")

    def test_orca_ctl_cli_dispatch_cross_repo_proxy_bypass_depth_and_worktree(self) -> None:
        codex_log = self.tmp_dir / "dispatch_codex.jsonl"
        write_codex_script(
            self.fake_bin,
            """
            tid = f"thr_disp_{os.getpid()}"
            turn_n = 0
            for msg in iter_stdin():
                method = msg.get("method")
                rpc_id = msg.get("id")
                if method == "initialize":
                    rpc_ok(rpc_id, {"serverInfo": {"name": "codex"}})
                elif method in ("thread/start", "thread/resume"):
                    rpc_ok(rpc_id, {"thread": {"id": tid, "model": "gpt-5.4"}})
                elif method == "turn/start":
                    turn_n += 1
                    ptext = prompt_text(msg.get("params") or {}, sep="")
                    record({"session_id": os.environ.get("ORCA_LITE_SESSION_ID"), "prompt": ptext})
                    turn_id = f"turn_{turn_n}"
                    rpc_ok(rpc_id, {"turn": {"id": turn_id}})
                    rpc_ev("turn/started", {"threadId": tid, "turn": {"id": turn_id}})
                    rpc_ev("item/completed", {"threadId": tid, "item": {"id": f"am_{turn_n}", "type": "agentMessage", "text": f"Ack: {ptext}"}})
                    rpc_ev("turn/completed", {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}})
            """,
            log_file=codex_log,
        )

        repo2_dir = self.tmp_dir / "service-api"
        init_git_repo(repo2_dir)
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
                "ORCA_LITE_URL": f"http://{self.host}:{self.port}",
                "ORCA_LITE_TOKEN": self.auth_token or "",
                "ORCA_LITE_SESSION_ID": parent_sid,
                "HTTP_PROXY": "http://127.0.0.1:1",
                "HTTPS_PROXY": "http://127.0.0.1:1",
                "ALL_PROXY": "http://127.0.0.1:1",
            }
        )

        def run_ctl(args: List[str], session_id: Optional[str] = None) -> subprocess.CompletedProcess[str]:
            env = dict(base_ctl_env)
            if session_id is not None:
                env["ORCA_LITE_SESSION_ID"] = session_id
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
            self.assertNotIn("ORCA_LITE_TOKEN=", dumped)
            self.assertNotIn("ORCA_LITE_URL=", dumped)
            self.assertNotIn("ORCA_LITE_SESSION_ID=", dumped)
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
        self.assertIn("Invalid ORCA_LITE_URL", json.loads(bad_url_proc.stderr)["error"])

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

        write_executable(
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

        write_executable(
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
            self.assertTrue(any(a.startswith("shell_environment_policy.set.ORCA_LITE_URL=") for a in argv))
        finally:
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
        self.assertNotIn("orca lite", pointer.lower())
        self.assertNotIn("orca lite", skill_text.lower())
        self.assertIn("built-in subagents", pointer)
        self.assertIn(str(skill_file), pointer)
        self.assertIn("ORCA_LITE_PARENT_SESSION_ID", pointer)

        received_log = self.tmp_dir / "ctl_claude_received.jsonl"
        write_claude_script(
            self.fake_bin,
            """
            for msg in iter_stdin():
                if msg.get("type") == "user":
                    content = msg.get("message", {}).get("content", "")
                    record({"content": content})
                    if "HOLD_TURN" in str(content):
                        time.sleep(0.5)
                    emit({"type": "system", "subtype": "init", "session_id": "cl-ctl-1", "model": "claude-sonnet-5-5"})
                    emit({"type": "assistant", "message": {"id": "m1", "model": "claude-sonnet-5-5", "content": [{"type": "text", "text": "ack"}], "usage": {"input_tokens": 10, "output_tokens": 5}}})
                    emit({"type": "result", "subtype": "success", "session_id": "cl-ctl-1", "usage": {"input_tokens": 10, "output_tokens": 5}})
            """,
            log_file=received_log,
            extra_imports="time",
            handle_version=False,
        )

        st_on, _, on_body = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude"},
        )
        self.assertEqual(st_on, 201)
        sid_on = on_body["session"]["id"]

        st_other, _, other_body = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude"},
        )
        self.assertEqual(st_other, 201)
        sid_other = other_body["session"]["id"]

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
            self.assertNotIn("orca lite", sent_lines[0].lower())
            self.assertFalse(sent_lines[0].startswith("/"))

            st_nonctl, _, _ = self.request(
                "POST",
                f"/api/sessions/{sid_other}/messages",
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
            self.request("DELETE", f"/api/sessions/{sid_on}")
            self.request("DELETE", f"/api/sessions/{sid_other}")

    def test_two_tier_permission_migration_validation_and_dispatch_defaults(self) -> None:
        legacy_db = self.tmp_dir / "legacy_perms.db"
        create_legacy_v1_db(
            legacy_db,
            include_diff_notes=False,
            extra_session_columns="mode TEXT NOT NULL DEFAULT 'chat',\npermission_mode TEXT",
            seed_sql="""
            INSERT INTO repos VALUES ('r1', 'demo', '/tmp/demo', 'main', '2026-01-01T00:00:00Z');
            INSERT INTO worktrees VALUES ('w1', 'r1', 'main', '/tmp/demo', 'main', 1, '2026-01-01T00:00:00Z');
            INSERT INTO sessions VALUES ('s_plan', 'w1', 'Plan', 'claude', 'claude', '/tmp/demo', NULL, '{}', '2026-01-01T00:00:00Z', 'chat', 'plan');
            INSERT INTO sessions VALUES ('s_def', 'w1', 'Def', 'claude', 'claude', '/tmp/demo', NULL, '{}', '2026-01-01T00:00:00Z', 'chat', 'default');
            INSERT INTO sessions VALUES ('s_acc', 'w1', 'Acc', 'codex', 'codex', '/tmp/demo', NULL, '{}', '2026-01-01T00:00:00Z', 'chat', 'acceptEdits');
            INSERT INTO sessions VALUES ('s_ro', 'w1', 'RO', 'codex', 'codex', '/tmp/demo', NULL, '{}', '2026-01-01T00:00:00Z', 'chat', 'read_only');
            INSERT INTO sessions VALUES ('s_null', 'w1', 'Null', 'codex', 'codex', '/tmp/demo', NULL, '{}', '2026-01-01T00:00:00Z', 'chat', NULL);
            """,
        )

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

        create_simple_claude(self.fake_bin, session_id="cl_perm_1", reply_text="ok", handle_help=True)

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
        ctl_bin = (Path(__file__).resolve().parent.parent / "bin" / "orca-ctl").resolve()
        first_line = ctl_bin.read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(first_line, "#!/usr/bin/env python3")

        skill_path = Path(orca_ctl_skill_path())
        self.assertTrue(skill_path.is_file())
        self.assertNotIn("orca lite", skill_path.read_text(encoding="utf-8").lower())
        self.assertNotIn("orca lite", build_orca_ctl_pointer().lower())

        codex_log = self.tmp_dir / "ctl_redesign_codex.jsonl"
        write_codex_script(
            self.fake_bin,
            """
            record({
                "kind": "spawn",
                "session_id": os.environ.get("ORCA_LITE_SESSION_ID"),
                "parent_session_id": os.environ.get("ORCA_LITE_PARENT_SESSION_ID"),
                "worktree_id": os.environ.get("ORCA_LITE_WORKTREE_ID"),
            })
            tid = f"thr_redesign_{os.getpid()}"
            turn_n = 0
            for msg in iter_stdin():
                method = msg.get("method")
                rpc_id = msg.get("id")
                if method == "initialize":
                    rpc_ok(rpc_id, {"serverInfo": {"name": "codex"}})
                elif method in ("thread/start", "thread/resume"):
                    record({"kind": method, "params": msg.get("params") or {}})
                    rpc_ok(rpc_id, {"thread": {"id": tid, "model": "gpt-5.4"}})
                elif method == "turn/start":
                    turn_n += 1
                    ptext = prompt_text(msg.get("params") or {}, sep="")
                    turn_id = f"turn_{turn_n}"
                    rpc_ok(rpc_id, {"turn": {"id": turn_id}})
                    rpc_ev("turn/started", {"threadId": tid, "turn": {"id": turn_id}})
                    if "HOLD_STEER" in ptext:
                        time.sleep(0.25)
                    rpc_ev("item/completed", {"threadId": tid, "item": {"id": f"am_{turn_n}", "type": "agentMessage", "text": f"Ack: {ptext}"}})
                    rpc_ev("turn/completed", {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}})
                elif method == "turn/steer":
                    record({"kind": "turn/steer", "params": msg.get("params") or {}})
                    rpc_ok(rpc_id, {})
            """,
            log_file=codex_log,
            extra_imports="time",
        )
        create_simple_claude(self.fake_bin, session_id="cl_redesign_1", reply_text="claude ok")

        def run_ctl(
            args: List[str],
            *,
            session_id: Optional[str] = None,
            worktree_id: Optional[str] = None,
        ) -> subprocess.CompletedProcess[str]:
            env = os.environ.copy()
            env["ORCA_LITE_URL"] = f"http://{self.host}:{self.port}"
            env["ORCA_LITE_TOKEN"] = self.auth_token or ""
            env.pop("ORCA_LITE_SESSION_ID", None)
            env.pop("ORCA_LITE_WORKTREE_ID", None)
            if session_id is not None:
                env["ORCA_LITE_SESSION_ID"] = session_id
            if worktree_id is not None:
                env["ORCA_LITE_WORKTREE_ID"] = worktree_id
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
        self.assertIn("ORCA_LITE_WORKTREE_ID", json.loads(wt_no_repo.stderr)["error"])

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
                starts[0]["params"]["config"]["shell_environment_policy.set.ORCA_LITE_PARENT_SESSION_ID"],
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

            with mock.patch("orca_lite.git_service.get_dirty_count", side_effect=AssertionError("git status storm")):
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

    def test_orca_ctl_repo_add_init_guards_and_send_jump_cards(self) -> None:
        write_claude_script(
            self.fake_bin,
            """
            for msg in iter_stdin():
                if msg.get("type") == "user":
                    content = str(msg.get("message", {}).get("content", ""))
                    if "HOLD_BUSY" in content:
                        time.sleep(2.0)
                    emit({"type": "system", "subtype": "init", "session_id": "cl-send-1", "model": "claude-sonnet-5-5"})
                    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": f"Ack: {content}"}]}})
                    emit({"type": "result", "subtype": "success", "is_error": False})
            """,
            extra_imports="time",
        )
        ctl_bin = str((Path(__file__).resolve().parent.parent / "bin" / "orca-ctl").resolve())
        base_env = os.environ.copy()
        base_env["ORCA_LITE_URL"] = f"http://{self.host}:{self.port}"
        base_env["ORCA_LITE_TOKEN"] = self.auth_token

        def run_ctl(argv: list[str], extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            env = dict(base_env)
            if extra_env:
                env.update(extra_env)
            return subprocess.run([ctl_bin, *argv], capture_output=True, text=True, env=env, timeout=15)

        fresh_dir = self.tmp_dir / "fresh-ctl-project"
        added_repo_id = ""
        sender_sid = ""
        target_sid = ""
        try:
            res_root = run_ctl(["repo", "add", "/", "--init"])
            self.assertNotEqual(res_root.returncode, 0)

            res_home = run_ctl(["repo", "add", str(Path.home()), "--init"])
            self.assertNotEqual(res_home.returncode, 0)

            res_init = run_ctl(["repo", "add", str(fresh_dir), "--init", "--branch", "main"])
            self.assertEqual(res_init.returncode, 0, res_init.stderr)
            init_data = json.loads(res_init.stdout)
            added_repo_id = init_data["repo"]["id"]
            self.assertEqual(init_data["repo"]["name"], "fresh-ctl-project")
            self.assertTrue((fresh_dir / ".git").exists())

            res_repos = run_ctl(["repos"])
            self.assertEqual(res_repos.returncode, 0, res_repos.stderr)
            repo_ids = {r["id"] for r in json.loads(res_repos.stdout)["repos"]}
            self.assertIn(added_repo_id, repo_ids)

            st_s, _, s_body = self.request(
                "POST", "/api/sessions", body={"worktree_id": self.wt_id, "agent_type": "claude", "title": "Sender"}
            )
            self.assertEqual(st_s, 201)
            sender_sid = s_body["session"]["id"]

            st_t, _, t_body = self.request(
                "POST", "/api/sessions", body={"worktree_id": self.wt_id, "agent_type": "claude", "title": "Target"}
            )
            self.assertEqual(st_t, 201)
            target_sid = t_body["session"]["id"]

            ws_target = RawWSClient(self.host, self.port, f"/ws/chat/{target_sid}?token={self.auth_token}")
            try:
                ws_target.recv_json(timeout=3.0)
                res_send = run_ctl(
                    ["send", target_sid, "--prompt", "HOLD_BUSY first message"],
                    extra_env={"ORCA_LITE_SESSION_ID": sender_sid},
                )
                self.assertEqual(res_send.returncode, 0, res_send.stderr)

                res_queue = run_ctl(
                    ["send", target_sid, "--queue", "--prompt", "queued follow-up"],
                    extra_env={"ORCA_LITE_SESSION_ID": sender_sid},
                )
                self.assertEqual(res_queue.returncode, 0, res_queue.stderr)
                q_payload = json.loads(res_queue.stdout)
                self.assertTrue(q_payload.get("queued"))

                self.drain_until(
                    ws_target,
                    lambda m, _: m.get("type") == "message_added"
                    and m.get("message", {}).get("role") == "assistant"
                    and "queued follow-up" in m.get("message", {}).get("content", ""),
                    timeout=8.0,
                )
                self.drain_until(
                    ws_target,
                    lambda m, _: m.get("type") == "status" and m.get("status") == "idle",
                    timeout=5.0,
                )
            finally:
                ws_target.close()

            _, _, sender_snap = self.request("GET", f"/api/sessions/{sender_sid}/messages")
            jump_cards = [m for m in sender_snap["messages"] if m.get("kind") == "dispatch"]
            self.assertEqual(len(jump_cards), 2)
            self.assertEqual(jump_cards[0]["metadata"]["child_session_id"], target_sid)
            self.assertEqual(jump_cards[0]["metadata"]["action"], "sent")
            self.assertEqual(jump_cards[1]["metadata"]["child_session_id"], target_sid)
            self.assertEqual(jump_cards[1]["metadata"]["action"], "queued")

            _, _, target_snap = self.request("GET", f"/api/sessions/{target_sid}/messages")
            user_msgs = [m for m in target_snap["messages"] if m.get("role") == "user"]
            self.assertEqual(len(user_msgs), 2)
            self.assertEqual(user_msgs[0]["metadata"]["from_session_id"], sender_sid)
            self.assertEqual(user_msgs[1]["metadata"]["from_session_id"], sender_sid)
        finally:
            if target_sid:
                self.request("DELETE", f"/api/sessions/{target_sid}")
            if sender_sid:
                self.request("DELETE", f"/api/sessions/{sender_sid}")
            if added_repo_id:
                self.request("DELETE", f"/api/repos/{added_repo_id}")


if __name__ == "__main__":
    unittest.main()
