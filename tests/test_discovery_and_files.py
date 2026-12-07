from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import stat
import time
import unittest
from unittest import mock
from urllib.parse import quote

from orca_lite import file_service
from orca_lite.app import OrcaApp
from orca_lite.chat.common import _build_tool_metadata, _summarize_codex_item_data
from orca_lite.chat.discovery import _probe_claude_models, _probe_codex_models
from orca_lite.chat.transcripts import discover_native_sessions, load_native_transcript

from tests.fake_clis import create_mock_claude, write_claude_script, write_codex_script
from tests.helpers import ChatTestBase, SAMPLE_JPEG, SAMPLE_PNG, SAMPLE_WEBP


class TestDiscoveryAndFiles(ChatTestBase):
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

    def test_probe_claude_and_codex_models_unbuffered_burst_read(self) -> None:
        claude_burst = write_claude_script(
            self.fake_bin,
            """
            req = json.loads(sys.stdin.readline())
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
            name="claude_burst",
            handle_version=False,
        )
        claude_models = _probe_claude_models(str(claude_burst))
        self.assertEqual([m["id"] for m in claude_models], ["claude-opus-4-6", "claude-sonnet-4-6"])
        self.assertEqual(claude_models[0]["supported_efforts"], ["low", "medium", "high"])

        codex_burst = write_codex_script(
            self.fake_bin,
            """
            for msg in iter_stdin():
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
            name="codex_burst",
            handle_version=False,
            app_server_help=False,
        )
        codex_models = _probe_codex_models(str(codex_burst))
        self.assertEqual([m["id"] for m in codex_models], ["gpt-5.4"])
        self.assertEqual(codex_models[0]["supported_efforts"], ["medium", "high"])
        self.assertTrue(codex_models[0]["is_default"])

    def test_image_attachment_upload_validation_serving_and_cleanup(self) -> None:
        create_mock_claude(self.fake_bin, self.tmp_dir / "cl_att_crud.jsonl")
        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={"worktree_id": self.wt_id, "agent_type": "claude"},
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        png_b64 = base64.b64encode(SAMPLE_PNG).decode("ascii")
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
        self.assertEqual(att["size"], len(SAMPLE_PNG))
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
        self.assertEqual(raw_bytes, SAMPLE_PNG)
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
                "data_base64": base64.b64encode(SAMPLE_JPEG).decode("ascii"),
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
            body={"media_type": "image/webp", "data_base64": base64.b64encode(SAMPLE_WEBP).decode("ascii")},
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

    def test_dynamic_slash_commands_and_codex_skills_endpoint(self) -> None:
        write_claude_script(
            self.fake_bin,
            """
            for msg in iter_stdin():
                if msg.get("type") == "control_request" and msg.get("request", {}).get("subtype") == "initialize":
                    reply_init(
                        msg,
                        commands=[
                            {"name": "compact", "description": "Free up context", "argumentHint": "", "builtin": True},
                            {"name": "code-review", "description": "Review diff", "argumentHint": "[--fix]", "aliases": ["review"], "builtin": True},
                            {"name": "__internal_hidden", "description": "Internal", "builtin": True},
                            {"name": "agents", "description": "(removed) Old command", "builtin": True},
                        ],
                    )
                    break
            """,
            handle_version=False,
        )
        write_codex_script(
            self.fake_bin,
            """
            for msg in iter_stdin():
                method = msg.get("method")
                if method == "initialize":
                    rpc_ok(msg["id"], {})
                elif method == "skills/list":
                    rpc_ok(
                        msg["id"],
                        {
                            "data": [{
                                "cwd": (msg.get("params", {}).get("cwds") or [""])[0],
                                "skills": [
                                    {"name": "verify-app", "description": "Verify app end to end", "scope": "repo", "enabled": True},
                                    {"name": "disabled-skill", "description": "Hidden", "scope": "user", "enabled": False},
                                    {"name": "docs:write", "description": "Full docs", "interface": {"displayName": "Docs", "shortDescription": "Edit docs"}, "scope": "user", "enabled": True},
                                ],
                            }]
                        },
                    )
                    break
            """,
            handle_version=False,
            app_server_help=False,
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

    def test_external_fs_view_directory_files_images_tilde_and_errors(self) -> None:
        ext_dir = self.tmp_dir / "external_browse"
        ext_dir.mkdir()
        (ext_dir / "zeta_dir").mkdir()
        (ext_dir / "AlphaDir").mkdir()
        notes_file = ext_dir / "notes.md"
        notes_file.write_text("# Hello\nWorld\n", encoding="utf-8")
        png_file = ext_dir / "photo.png"
        png_file.write_bytes(SAMPLE_PNG)
        svg_file = ext_dir / "vector.svg"
        svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"></svg>'
        svg_file.write_bytes(svg_bytes)
        (ext_dir / "dangling.txt").symlink_to(ext_dir / "missing_target.txt")

        st, _, dir_view = self.request("GET", f"/api/fs/view?path={quote(str(ext_dir), safe='')}")
        self.assertEqual(st, 200)
        self.assertEqual(dir_view["kind"], "dir")
        self.assertEqual(dir_view["path"], os.path.realpath(ext_dir))
        self.assertEqual(dir_view["parent"], os.path.realpath(ext_dir.parent))
        self.assertFalse(dir_view["truncated"])
        names = [e["name"] for e in dir_view["entries"]]
        self.assertEqual(names, ["AlphaDir", "zeta_dir", "notes.md", "photo.png", "vector.svg"])
        self.assertEqual([e["type"] for e in dir_view["entries"][:2]], ["dir", "dir"])
        self.assertEqual([e["size"] for e in dir_view["entries"][:2]], [None, None])
        self.assertEqual(dir_view["entries"][2]["type"], "file")
        self.assertEqual(dir_view["entries"][2]["size"], len("# Hello\nWorld\n"))

        st_root, _, root_view = self.request("GET", f"/api/fs/view?path={quote('/', safe='')}")
        self.assertEqual(st_root, 200)
        self.assertEqual(root_view["kind"], "dir")
        self.assertIsNone(root_view["parent"])

        trunc_dir = self.tmp_dir / "external_trunc"
        trunc_dir.mkdir()
        for name in ("dir_b", "Dir_A", "dir_c"):
            (trunc_dir / name).mkdir()
        for idx in range(4):
            (trunc_dir / f"file_{idx}.txt").write_text(f"f{idx}", encoding="utf-8")
        with mock.patch.object(file_service, "_MAX_EXTERNAL_DIR_ENTRIES", 5):
            st_tr, _, tr_view = self.request("GET", f"/api/fs/view?path={quote(str(trunc_dir), safe='')}")
        self.assertEqual(st_tr, 200)
        self.assertTrue(tr_view["truncated"])
        self.assertEqual(len(tr_view["entries"]), 5)
        self.assertEqual([e["name"] for e in tr_view["entries"][:3]], ["Dir_A", "dir_b", "dir_c"])

        st_txt, _, txt_view = self.request("GET", f"/api/fs/view?path={quote(str(notes_file), safe='')}")
        self.assertEqual(st_txt, 200)
        self.assertEqual(txt_view["kind"], "file")
        self.assertFalse(txt_view["is_binary"])
        self.assertEqual(txt_view["language"], "markdown")
        self.assertEqual(txt_view["line_count"], 2)
        self.assertEqual(txt_view["content"], "# Hello\nWorld\n")

        home_file = self.fake_home / "tilde_note.txt"
        home_file.write_text("from home\n", encoding="utf-8")
        st_tilde, _, tilde_view = self.request("GET", f"/api/fs/view?path={quote('~/tilde_note.txt', safe='')}")
        self.assertEqual(st_tilde, 200)
        self.assertEqual(tilde_view["kind"], "file")
        self.assertEqual(tilde_view["path"], os.path.realpath(home_file))
        self.assertEqual(tilde_view["content"], "from home\n")

        st_png, _, png_view = self.request("GET", f"/api/fs/view?path={quote(str(png_file), safe='')}")
        self.assertEqual(st_png, 200)
        self.assertEqual(png_view["kind"], "image")
        self.assertEqual(png_view["media_type"], "image/png")
        self.assertTrue(png_view["is_binary"])
        self.assertEqual(png_view["language"], "image")
        self.assertEqual(png_view["content"], "")
        self.assertEqual(png_view["size"], len(SAMPLE_PNG))

        st_svg, _, svg_view = self.request("GET", f"/api/fs/view?path={quote(str(svg_file), safe='')}")
        self.assertEqual(st_svg, 200)
        self.assertEqual(svg_view["kind"], "image")
        self.assertEqual(svg_view["media_type"], "image/svg+xml")
        self.assertTrue(svg_view["is_binary"])
        self.assertEqual(svg_view["content"], "")

        if hasattr(os, "mkfifo"):
            fifo_path = self.tmp_dir / "pipe_node"
            os.mkfifo(fifo_path)
            st_fifo, _, _ = self.request("GET", f"/api/fs/view?path={quote(str(fifo_path), safe='')}")
            self.assertEqual(st_fifo, 400)
            st_fifo_raw, _, _ = self.request_bytes("GET", f"/api/fs/raw?path={quote(str(fifo_path), safe='')}")
            self.assertEqual(st_fifo_raw, 400)

        missing_path = self.tmp_dir / "does_not_exist_anywhere.txt"
        st_404, _, _ = self.request("GET", f"/api/fs/view?path={quote(str(missing_path), safe='')}")
        self.assertEqual(st_404, 404)

        st_rel, _, _ = self.request("GET", "/api/fs/view?path=relative/file.txt")
        self.assertEqual(st_rel, 400)

        st_null, _, _ = self.request("GET", "/api/fs/view?path=%2Ftmp%2Fbad%00file")
        self.assertEqual(st_null, 403)

    def test_raw_image_endpoints_worktree_allow_dir_and_security(self) -> None:
        (self.repo_dir / "src" / "sub").mkdir(parents=True)
        (self.repo_dir / "src" / "sub" / "deep.py").write_text("x = 1\n", encoding="utf-8")
        assets_dir = self.repo_dir / "assets"
        assets_dir.mkdir()
        (assets_dir / "pic.png").write_bytes(SAMPLE_PNG)
        (assets_dir / "readme.txt").write_text("plain text\n", encoding="utf-8")

        outside_png = self.tmp_dir / "outside_pic.png"
        outside_png.write_bytes(SAMPLE_PNG)
        outside_svg = self.tmp_dir / "outside_icon.svg"
        svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        outside_svg.write_bytes(svg_bytes)
        outside_py = self.tmp_dir / "outside_code.py"
        outside_py.write_text("print(1)\n", encoding="utf-8")
        (assets_dir / "escape.png").symlink_to(outside_png)

        st_no_dir, _, _ = self.request("GET", f"/api/worktrees/{self.wt_id}/file?path=src")
        self.assertEqual(st_no_dir, 400)

        st_dir, _, src_dir = self.request("GET", f"/api/worktrees/{self.wt_id}/file?path=src&allow_dir=1")
        self.assertEqual(st_dir, 200)
        self.assertEqual(src_dir["kind"], "dir")
        self.assertEqual(src_dir["path"], "src")
        self.assertEqual(src_dir["parent"], "")
        self.assertFalse(src_dir["truncated"])
        self.assertEqual([e["name"] for e in src_dir["entries"]], ["sub"])

        st_sub, _, sub_dir = self.request("GET", f"/api/worktrees/{self.wt_id}/file?path=src/sub&allow_dir=1")
        self.assertEqual(st_sub, 200)
        self.assertEqual(sub_dir["kind"], "dir")
        self.assertEqual(sub_dir["parent"], "src")

        st_wt_root, _, wt_root = self.request("GET", f"/api/worktrees/{self.wt_id}/file?path=&allow_dir=1")
        self.assertEqual(st_wt_root, 200)
        self.assertEqual(wt_root["kind"], "dir")
        self.assertEqual(wt_root["path"], "")
        self.assertIsNone(wt_root["parent"])

        st_wt_img_meta, _, wt_img_meta = self.request("GET", f"/api/worktrees/{self.wt_id}/file?path=assets/pic.png")
        self.assertEqual(st_wt_img_meta, 200)
        self.assertEqual(wt_img_meta["kind"], "image")
        self.assertEqual(wt_img_meta["media_type"], "image/png")

        st_wt_raw, wt_hdrs, wt_bytes = self.request_bytes(
            "GET", f"/api/worktrees/{self.wt_id}/file/raw?path=assets/pic.png"
        )
        self.assertEqual(st_wt_raw, 200)
        self.assertEqual(wt_bytes, SAMPLE_PNG)
        self.assertEqual(wt_hdrs.get("content-type"), "image/png")
        self.assertEqual(wt_hdrs.get("cache-control"), "no-store")
        self.assertEqual(wt_hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(wt_hdrs.get("content-security-policy"), "default-src 'none'; sandbox")

        st_fs_raw, fs_hdrs, fs_bytes = self.request_bytes(
            "GET", f"/api/fs/raw?path={quote(str(outside_svg), safe='')}"
        )
        self.assertEqual(st_fs_raw, 200)
        self.assertEqual(fs_bytes, svg_bytes)
        self.assertEqual(fs_hdrs.get("content-type"), "image/svg+xml")
        self.assertEqual(fs_hdrs.get("cache-control"), "no-store")
        self.assertEqual(fs_hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(fs_hdrs.get("content-security-policy"), "default-src 'none'; sandbox")

        st_415_wt, _, _ = self.request_bytes("GET", f"/api/worktrees/{self.wt_id}/file/raw?path=assets/readme.txt")
        self.assertEqual(st_415_wt, 415)
        st_415_fs, _, _ = self.request_bytes("GET", f"/api/fs/raw?path={quote(str(outside_py), safe='')}")
        self.assertEqual(st_415_fs, 415)

        with mock.patch.object(file_service, "_MAX_IMAGE_BYTES", 8):
            st_413_fs, _, _ = self.request_bytes("GET", f"/api/fs/raw?path={quote(str(outside_png), safe='')}")
            self.assertEqual(st_413_fs, 413)
            st_413_wt, _, _ = self.request_bytes(
                "GET", f"/api/worktrees/{self.wt_id}/file/raw?path=assets/pic.png"
            )
            self.assertEqual(st_413_wt, 413)

        for bad_path in ("../outside_pic.png", "/etc/passwd", ".git/config.png", "assets/escape.png"):
            st_esc, _, _ = self.request_bytes(
                "GET", f"/api/worktrees/{self.wt_id}/file/raw?path={quote(bad_path, safe='')}"
            )
            self.assertEqual(st_esc, 403, f"Expected 403 for worktree raw path {bad_path}, got {st_esc}")

        for method, ep in (
            ("PUT", "/api/fs/view"),
            ("POST", "/api/fs/view"),
            ("DELETE", "/api/fs/view"),
            ("PUT", "/api/fs/file"),
            ("PUT", "/api/fs/raw"),
        ):
            st_mut, _, _ = self.request(method, ep, body={"path": str(outside_py), "content": "nope"})
            self.assertIn(st_mut, (404, 405), f"Expected 404/405 for {method} {ep}, got {st_mut}")

        st_unauth_view, _, _ = self.request(
            "GET", f"/api/fs/view?path={quote(str(outside_py), safe='')}", auth=False
        )
        self.assertEqual(st_unauth_view, 401)
        st_unauth_raw, _, _ = self.request_bytes(
            "GET", f"/api/fs/raw?path={quote(str(outside_png), safe='')}", auth=False
        )
        self.assertEqual(st_unauth_raw, 401)
        st_unauth_wt_raw, _, _ = self.request_bytes(
            "GET", f"/api/worktrees/{self.wt_id}/file/raw?path=assets/pic.png", auth=False
        )
        self.assertEqual(st_unauth_wt_raw, 401)

        st_login, login_hdrs, _ = self.request(
            "POST", "/api/auth/login", body={"token": self.auth_token}, auth=False
        )
        self.assertEqual(st_login, 200)
        cookie_hdr = login_hdrs["set-cookie"].split(";", 1)[0]
        st_cookie_raw, _, cookie_bytes = self.request_bytes(
            "GET",
            f"/api/fs/raw?path={quote(str(outside_png), safe='')}",
            headers={"Cookie": cookie_hdr},
            auth=False,
        )
        self.assertEqual(st_cookie_raw, 200)
        self.assertEqual(cookie_bytes, SAMPLE_PNG)

        loop_a = self.repo_dir / "loop_a.png"
        loop_b = self.repo_dir / "loop_b.png"
        try:
            os.symlink("loop_b.png", loop_a)
            os.symlink("loop_a.png", loop_b)
            st_ls, _, ls_body = self.request("GET", f"/api/worktrees/{self.wt_id}/files")
            self.assertEqual(st_ls, 200)
            self.assertNotIn("loop_a.png", [e["name"] for e in ls_body["entries"]])
            st_lf, _, _ = self.request("GET", f"/api/worktrees/{self.wt_id}/file?path=loop_a.png")
            self.assertEqual(st_lf, 400)
            st_ld, _, _ = self.request("GET", f"/api/worktrees/{self.wt_id}/file?path=loop_a.png&allow_dir=1")
            self.assertEqual(st_ld, 400)
            st_lr, _, _ = self.request_bytes("GET", f"/api/worktrees/{self.wt_id}/file/raw?path=loop_a.png")
            self.assertEqual(st_lr, 400)
        finally:
            for p in (loop_a, loop_b):
                if p.is_symlink():
                    p.unlink()


if __name__ == "__main__":
    unittest.main()
