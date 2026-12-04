from __future__ import annotations

import base64
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import stat
import time
import unittest
from unittest import mock

from orca_lite import __version__
from orca_lite.models import SessionRecord
from orca_lite.server import OrcaRequestHandler
from orca_lite.store import Store

from tests.fake_clis import create_mock_claude
from tests.helpers import ChatTestBase, OrcaTestBase, RawWSClient, init_git_repo


class TestAuthAndSecurity(OrcaTestBase):
    def test_auth_login_cookie_header_and_rejection(self) -> None:
        status, _, body = self.request("GET", "/api/auth/status", auth=False)
        self.assertEqual(status, 200)
        self.assertTrue(body["auth_required"])
        self.assertFalse(body["authenticated"])

        status, _, _ = self.request("GET", "/api/health", auth=False)
        self.assertEqual(status, 401)

        status, _, _ = self.request("GET", "/api/repos", headers={"X-Orca-Token": "wrong"}, auth=False)
        self.assertEqual(status, 401)

        status, _, _ = self.request("POST", "/api/auth/login", body={"token": "wrong"}, auth=False)
        self.assertEqual(status, 401)

        status, headers, body = self.request(
            "POST", "/api/auth/login", body={"token": self.auth_token}, auth=False
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        set_cookie = headers.get("set-cookie", "")
        self.assertIn(f"orca_session={self.auth_token}", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)

        cookie_header = set_cookie.split(";", 1)[0]
        status, _, body = self.request("GET", "/api/auth/status", headers={"Cookie": cookie_header}, auth=False)
        self.assertEqual(status, 200)
        self.assertTrue(body["authenticated"])

        status, _, body = self.request("GET", "/api/health", headers={"Cookie": cookie_header}, auth=False)
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])

        status, _, body = self.request("GET", "/api/health", auth=True)
        self.assertEqual(status, 200)
        self.assertEqual(body["version"], __version__)

        ws_rejected = RawWSClient(self.host, self.port, "/ws/events")
        self.assertEqual(ws_rejected.status_code, 401)
        ws_rejected.close()

        ws_ok = RawWSClient(self.host, self.port, f"/ws/events?token={self.auth_token}")
        self.assertEqual(ws_ok.status_code, 101)
        ws_ok.close()

    def test_gateway_env_inspection_and_redaction(self) -> None:
        old_env = os.environ.copy()
        try:
            os.environ["ANTHROPIC_BASE_URL"] = "https://gateway.corp.internal/anthropic"
            os.environ["OPENAI_BASE_URL"] = "https://gateway.corp.internal/openai"
            os.environ["ANTHROPIC_AUTH_TOKEN"] = "super-secret-corp-token"
            os.environ.pop("OPENAI_API_KEY", None)
            status, _, body = self.request("GET", "/api/health")
            self.assertEqual(status, 200)
            gw = body["gateway_env"]
            self.assertEqual(gw["ANTHROPIC_BASE_URL"], "https://gateway.corp.internal/anthropic")
            self.assertEqual(gw["OPENAI_BASE_URL"], "https://gateway.corp.internal/openai")
            self.assertEqual(gw["ANTHROPIC_AUTH_TOKEN"], "***set***")
            self.assertEqual(gw["OPENAI_API_KEY"], "")
            self.assertNotIn("super-secret-corp-token", json.dumps(body))
        finally:
            os.environ.clear()
            os.environ.update(old_env)

    def test_static_serving_and_traversal_blocked(self) -> None:
        status, headers, body = self.request("GET", "/", auth=False)
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["content-type"])
        self.assertIn("Orca", body)

        status, headers, body = self.request("GET", "/app.js", auth=False)
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers["content-type"])
        self.assertIn("console.log", body)

        for bad_path in ("/../secret.txt", "/static/%2e%2e/secret.txt", "/%2e%2e/secret.txt"):
            status, _, body = self.request("GET", bad_path, auth=False)
            self.assertEqual(status, 403, f"Expected 403 for {bad_path}, got {status}")
            self.assertNotIn("TOP_SECRET", str(body))

        escape_link = self.static_dir / "escape.txt"
        escape_link.symlink_to(self.tmp_dir / "secret.txt")
        status, _, body = self.request("GET", "/escape.txt", auth=False)
        self.assertEqual(status, 403)
        self.assertNotIn("TOP_SECRET", str(body))

    def test_static_etag_caching_and_version_injection(self) -> None:
        (self.static_dir / "index.html").write_text(
            "<html><body>Orca __ORCA_VERSION__</body></html>",
            encoding="utf-8",
        )
        vendor_dir = self.static_dir / "vendor"
        vendor_dir.mkdir(exist_ok=True)
        (vendor_dir / "lib.js").write_text("window.ORCA_VENDOR = 1;", encoding="utf-8")

        conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
        try:
            conn.request("GET", "/")
            resp = conn.getresponse()
            body = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn(__version__, body)
            self.assertNotIn("__ORCA_VERSION__", body)
            self.assertEqual(resp.getheader("Cache-Control"), "no-cache")
            etag_idx = resp.getheader("ETag")
            self.assertIsNotNone(etag_idx)
            assert etag_idx is not None
            self.assertTrue(etag_idx.startswith('"') and etag_idx.endswith('"'))

            conn.request("GET", "/", headers={"If-None-Match": etag_idx})
            resp304 = conn.getresponse()
            self.assertEqual(resp304.read(), b"")
            self.assertEqual(resp304.status, 304)
            self.assertEqual(resp304.getheader("ETag"), etag_idx)
            self.assertEqual(resp304.getheader("Cache-Control"), "no-cache")

            conn.request("GET", "/", headers={"If-None-Match": f'"other", W/{etag_idx}'})
            resp_weak = conn.getresponse()
            self.assertEqual(resp_weak.read(), b"")
            self.assertEqual(resp_weak.status, 304)

            conn.request("GET", "/", headers={"If-None-Match": "*"})
            resp_star = conn.getresponse()
            self.assertEqual(resp_star.read(), b"")
            self.assertEqual(resp_star.status, 304)

            conn.request("GET", "/app.js")
            resp_js = conn.getresponse()
            self.assertEqual(resp_js.status, 200)
            self.assertEqual(resp_js.read(), b"console.log('ok');")
            self.assertEqual(resp_js.getheader("Cache-Control"), "no-cache")
            self.assertIsNotNone(resp_js.getheader("ETag"))

            conn.request("GET", "/vendor/lib.js")
            resp_v = conn.getresponse()
            self.assertEqual(resp_v.status, 200)
            self.assertEqual(resp_v.read(), b"window.ORCA_VENDOR = 1;")
            self.assertEqual(resp_v.getheader("Cache-Control"), "public, max-age=604800")
            etag_vendor = resp_v.getheader("ETag")
            self.assertIsNotNone(etag_vendor)
            assert etag_vendor is not None

            conn.request("GET", "/vendor/lib.js", headers={"If-None-Match": etag_vendor})
            resp_v304 = conn.getresponse()
            self.assertEqual(resp_v304.read(), b"")
            self.assertEqual(resp_v304.status, 304)
            self.assertEqual(resp_v304.getheader("ETag"), etag_vendor)
            self.assertEqual(resp_v304.getheader("Cache-Control"), "public, max-age=604800")

            conn.request("GET", "/vendor/lib.js", headers={"If-None-Match": '"stale"'})
            resp_v200 = conn.getresponse()
            self.assertEqual(resp_v200.status, 200)
            self.assertEqual(resp_v200.read(), b"window.ORCA_VENDOR = 1;")
        finally:
            conn.close()


class TestNoAuthMode(OrcaTestBase):
    auth_required = False
    auth_token = None

    def test_no_auth_allows_unauthenticated_access(self) -> None:
        status, _, body = self.request("GET", "/api/auth/status", auth=False)
        self.assertEqual(status, 200)
        self.assertFalse(body["auth_required"])
        self.assertTrue(body["authenticated"])

        status, _, body = self.request("GET", "/api/health", auth=False)
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])

        other_port = self.port + 1 if self.port < 65000 else self.port - 1
        ws_bad = RawWSClient(
            self.host,
            self.port,
            "/ws/events",
            headers={"Origin": f"http://127.0.0.1:{other_port}"},
        )
        self.assertEqual(ws_bad.status_code, 403)
        ws_bad.close()


class TestSecurityAndHardening(OrcaTestBase):
    def test_cswsh_and_cross_port_origin_csrf_rejection(self) -> None:
        other_port = self.port + 1 if self.port < 65000 else self.port - 1
        bad_origins = (
            f"http://127.0.0.1:{other_port}",
            "https://evil.example",
            "null",
            f"http://127.0.0.1:{self.port}/extra",
        )
        for bad_origin in bad_origins:
            ws_bad = RawWSClient(
                self.host,
                self.port,
                f"/ws/events?token={self.auth_token}",
                headers={"Origin": bad_origin},
            )
            self.assertEqual(ws_bad.status_code, 403, f"Expected 403 for WS Origin {bad_origin}")
            ws_bad.close()

            for method in ("POST", "DELETE", "PUT", "PATCH"):
                status, _, _ = self.raw_http_request(
                    method,
                    "/api/repos",
                    raw_body=b"{}" if method != "DELETE" else None,
                    headers={"Origin": bad_origin, "Content-Type": "application/json"},
                )
                self.assertEqual(status, 403, f"Expected 403 for {method} Origin {bad_origin}")

        same_origin = f"http://{self.host}:{self.port}"
        ws_ok = RawWSClient(
            self.host,
            self.port,
            f"/ws/events?token={self.auth_token}",
            headers={"Origin": same_origin},
        )
        self.assertEqual(ws_ok.status_code, 101)
        ws_ok.close()

        status, _, body = self.request(
            "POST",
            "/api/auth/login",
            body={"token": self.auth_token},
            headers={"Origin": same_origin},
            auth=False,
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])

    def test_non_json_content_type_rejected_and_json_charset_accepted(self) -> None:
        for bad_headers in (
            {"Content-Type": "text/plain"},
            {"Content-Type": "application/x-www-form-urlencoded"},
            {},
        ):
            status, _, _ = self.raw_http_request(
                "POST",
                "/api/auth/login",
                raw_body=json.dumps({"token": self.auth_token}).encode("utf-8"),
                headers=bad_headers,
                auth=False,
            )
            self.assertEqual(status, 415)

        status, _, body = self.raw_http_request(
            "POST",
            "/api/auth/login",
            raw_body=json.dumps({"token": self.auth_token}).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
            auth=False,
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])

    def test_db_file_and_dir_permissions_0600_and_0700(self) -> None:
        data_dir = self.tmp_dir / "private_store"
        db_file = data_dir / "orca.db"
        store = Store(str(db_file))
        try:
            store.upsert_repo("demo", "/tmp/demo", "main")
            dir_mode = stat.S_IMODE(os.stat(data_dir).st_mode)
            db_mode = stat.S_IMODE(os.stat(db_file).st_mode)
            self.assertEqual(dir_mode, 0o700)
            self.assertEqual(db_mode, 0o600)
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{db_file}{suffix}")
                if sidecar.exists():
                    self.assertEqual(stat.S_IMODE(os.stat(sidecar).st_mode), 0o600)
        finally:
            store.close()

    def test_env_override_redaction_and_child_delivery(self) -> None:
        repo_dir = self.tmp_dir / "env-repo"
        init_git_repo(repo_dir)
        _, _, reg = self.request("POST", "/api/repos", body={"path": str(repo_dir)})
        wt_id = reg["repo"]["worktrees"][0]["id"]

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={
                "worktree_id": wt_id,
                "agent_type": "custom",
                "command": "/usr/bin/python3 -c 'import os, time; print(os.environ.get(\"OPENAI_API_KEY\") + \":\" + os.environ.get(\"SAFE_LABEL\"), flush=True); time.sleep(2)'",
                "env": {
                    "OPENAI_API_KEY": "sk-real-secret-999",
                    "CUSTOM_AUTH_TOKEN": "tok-hidden-888",
                    "DB_PASSWORD": "pw-hidden-777",
                    "SAFE_LABEL": "visible-ok",
                },
            },
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]
        try:
            self.assertNotIn("sk-real-secret-999", json.dumps(created))
            self.assertNotIn("tok-hidden-888", json.dumps(created))
            self.assertNotIn("pw-hidden-777", json.dumps(created))
            env_summary = json.loads(created["session"]["env_overrides_json"])
            self.assertEqual(env_summary["OPENAI_API_KEY"], "***redacted***")
            self.assertEqual(env_summary["CUSTOM_AUTH_TOKEN"], "***redacted***")
            self.assertEqual(env_summary["DB_PASSWORD"], "***redacted***")
            self.assertEqual(env_summary["SAFE_LABEL"], "visible-ok")

            stored = self.app.store.get_session(sid)
            self.assertIsNotNone(stored)
            assert stored is not None
            self.assertNotIn("sk-real-secret-999", stored.env_overrides_json)
            self.assertEqual(stored.env_overrides()["OPENAI_API_KEY"], "***redacted***")

            ws = RawWSClient(self.host, self.port, f"/ws/sessions/{sid}?token={self.auth_token}")
            try:
                collected = bytearray()
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    try:
                        msg = ws.recv_json(timeout=0.5)
                    except (socket.timeout, EOFError):
                        break
                    if msg.get("type") == "output":
                        collected.extend(base64.b64decode(msg["data"]))
                        if b"sk-real-secret-999:visible-ok" in collected:
                            break
                self.assertIn(b"sk-real-secret-999:visible-ok", collected)
            finally:
                ws.close()
        finally:
            self.request("DELETE", f"/api/sessions/{sid}")

        legacy_rec = SessionRecord(
            id="legacy1",
            worktree_id=wt_id,
            title="Legacy",
            agent_type="shell",
            command="/bin/sh",
            cwd=str(repo_dir),
            tmux_session=None,
            env_overrides_json=json.dumps({"MY_SECRET": "raw-val", "PLAIN": "ok"}),
            created_at="2026-01-01T00:00:00Z",
        )
        legacy_dict = legacy_rec.to_dict()
        self.assertNotIn("raw-val", legacy_dict["env_overrides_json"])
        self.assertEqual(json.loads(legacy_dict["env_overrides_json"])["MY_SECRET"], "***redacted***")
        self.assertEqual(json.loads(legacy_dict["env_overrides_json"])["PLAIN"], "ok")

    def test_proxy_and_gateway_url_credential_redaction(self) -> None:
        old_env = os.environ.copy()
        try:
            os.environ["HTTP_PROXY"] = "http://alice:p@ssword@proxy.corp:8080/path"
            os.environ["HTTPS_PROXY"] = "https://bob:secret@proxy.corp:8443"
            os.environ["ANTHROPIC_BASE_URL"] = "https://keyuser:keypass@gw.corp/anthropic"
            os.environ["OPENAI_BASE_URL"] = "https://tokenonly@gw.corp/openai"
            os.environ["OPENAI_API_BASE"] = "https://plain.corp/v1"
            status, _, body = self.request("GET", "/api/health")
            self.assertEqual(status, 200)
            gw = body["gateway_env"]
            self.assertEqual(gw["HTTP_PROXY"], "http://***@proxy.corp:8080/path")
            self.assertEqual(gw["HTTPS_PROXY"], "https://***@proxy.corp:8443")
            self.assertEqual(gw["ANTHROPIC_BASE_URL"], "https://***@gw.corp/anthropic")
            self.assertEqual(gw["OPENAI_BASE_URL"], "https://***@gw.corp/openai")
            self.assertEqual(gw["OPENAI_API_BASE"], "https://plain.corp/v1")
            serialized = json.dumps(body)
            for secret in ("alice", "p@ssword", "bob", "secret", "keyuser", "keypass", "tokenonly"):
                self.assertNotIn(secret, serialized)
        finally:
            os.environ.clear()
            os.environ.update(old_env)

    def test_log_message_scrubs_query_token(self) -> None:
        captured = io.StringIO()
        handler = OrcaRequestHandler.__new__(OrcaRequestHandler)
        handler.server = self.server
        handler.client_address = ("127.0.0.1", 12345)
        self.app.quiet = False
        try:
            with mock.patch("sys.stderr", captured):
                handler.log_message(
                    '"%s" %s %s',
                    "GET /ws/events?foo=1&token=leaked-secret-xyz&bar=2 HTTP/1.1",
                    "101",
                    "-",
                )
        finally:
            self.app.quiet = True
        logged = captured.getvalue()
        self.assertNotIn("leaked-secret-xyz", logged)
        self.assertIn("token=***", logged)
        self.assertIn("bar=2", logged)

    def test_cli_token_file_and_legacy_token(self) -> None:
        cli_path = Path(__file__).resolve().parent.parent / "orca_lite.py"
        spec = importlib.util.spec_from_file_location("orca_lite_cli_mod", str(cli_path))
        assert spec is not None and spec.loader is not None
        cli_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli_mod)

        token_file = self.tmp_dir / "auth.token"
        token_file.write_text("file-token-abc\n", encoding="utf-8")
        args_file = cli_mod.build_parser().parse_args(["--token-file", str(token_file)])
        self.assertEqual(cli_mod.resolve_auth_token(args_file), "file-token-abc")

        args_flag = cli_mod.build_parser().parse_args(["--token", "cli-token-def"])
        self.assertEqual(cli_mod.resolve_auth_token(args_flag), "cli-token-def")


class TestHTTPKeepaliveFraming(ChatTestBase):
    def test_keepalive_framing_on_steer_rewind_interrupt_and_415_content_type(self) -> None:
        log_file = self.tmp_dir / "claude_ka_log.jsonl"
        create_mock_claude(self.fake_bin, log_file)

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
                    "X-Orca-Token": self.auth_token or "",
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
                    "X-Orca-Token": self.auth_token or "",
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
                    "X-Orca-Token": self.auth_token or "",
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
                headers={"X-Orca-Token": self.auth_token or ""},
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
                            "X-Orca-Token": self.auth_token or "",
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


if __name__ == "__main__":
    unittest.main()
