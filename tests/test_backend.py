from __future__ import annotations

import atexit
import base64
import hashlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from orca_web import __version__, file_service, git_service
from orca_web.chat import clear_cli_capability_cache
from orca_web.models import SessionRecord, ValidationError
from orca_web.pty_manager import (
    BRACKETED_PASTE_END,
    BRACKETED_PASTE_START,
    _trim_utf8_buffer,
    detect_agents,
    format_pty_input,
    resolve_command,
)
from orca_web.server import OrcaApp, OrcaHTTPServer, OrcaRequestHandler
from orca_web.store import Store
from orca_web.websocket import WebSocketConnection


_TEMPLATE_GIT_REPO: Optional[Path] = None
_STUB_CLI_BIN_DIR: Optional[Path] = None


def _get_stub_cli_bin_dir() -> Path:
    global _STUB_CLI_BIN_DIR
    if _STUB_CLI_BIN_DIR is None or not _STUB_CLI_BIN_DIR.is_dir():
        stub_dir = Path(tempfile.mkdtemp(prefix="orca_stub_cli_"))
        atexit.register(shutil.rmtree, stub_dir, True)
        claude_stub = stub_dir / "claude"
        claude_stub.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "--version" ]; then echo "2.1.0 (Claude Code)"; exit 0; fi\n'
            "exit 0\n",
            encoding="utf-8",
        )
        os.chmod(claude_stub, 0o755)
        codex_stub = stub_dir / "codex"
        codex_stub.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "--version" ]; then echo "codex-cli 0.172.0"; exit 0; fi\n'
            'if [ "$1" = "app-server" ] && [ "$2" = "--help" ]; then echo "Usage: codex app-server"; exit 0; fi\n'
            "exit 1\n",
            encoding="utf-8",
        )
        os.chmod(codex_stub, 0o755)
        _STUB_CLI_BIN_DIR = stub_dir
    return _STUB_CLI_BIN_DIR


def _get_template_git_repo() -> Path:
    global _TEMPLATE_GIT_REPO
    if _TEMPLATE_GIT_REPO is None or not (_TEMPLATE_GIT_REPO / ".git").is_dir():
        tpl = Path(tempfile.mkdtemp(prefix="orca_git_tpl_"))
        atexit.register(shutil.rmtree, tpl, True)
        subprocess.run(["git", "init", "-b", "main"], cwd=str(tpl), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@orca.local"], cwd=str(tpl), check=True)
        subprocess.run(["git", "config", "user.name", "Orca Tester"], cwd=str(tpl), check=True)
        (tpl / "app.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=str(tpl), check=True)
        subprocess.run(["git", "commit", "-m", "initial commit"], cwd=str(tpl), check=True, capture_output=True)
        _TEMPLATE_GIT_REPO = tpl
    return _TEMPLATE_GIT_REPO


def _init_git_repo(repo_dir: Path) -> None:
    shutil.copytree(_get_template_git_repo(), repo_dir, dirs_exist_ok=True)


class RawWSClient:
    def __init__(
        self,
        host: str,
        port: int,
        path: str,
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 5.0,
    ) -> None:
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        req_lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host}:{port}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ]
        if headers:
            for k, v in headers.items():
                req_lines.append(f"{k}: {v}")
        req_lines.append("")
        req_lines.append("")
        self.sock.sendall("\r\n".join(req_lines).encode("ascii"))

        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise EOFError("Connection closed during handshake")
            buf.extend(chunk)
        header_end = buf.index(b"\r\n\r\n")
        header_block = buf[:header_end].decode("ascii", errors="replace")
        self._buf = bytearray(buf[header_end + 4 :])

        status_line = header_block.splitlines()[0]
        self.status_code = int(status_line.split(" ")[1])
        self.response_headers: Dict[str, str] = {}
        for line in header_block.splitlines()[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                self.response_headers[k.strip().lower()] = v.strip()
        if self.status_code == 101:
            expected = base64.b64encode(
                hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
            ).decode("ascii")
            if self.response_headers.get("sec-websocket-accept") != expected:
                raise AssertionError("Invalid Sec-WebSocket-Accept")

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise EOFError("WebSocket closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def send_frame(self, opcode: int, payload: bytes, fin: bool = True) -> None:
        first = (0x80 if fin else 0x00) | (opcode & 0x0F)
        length = len(payload)
        mask = secrets.token_bytes(4)
        if length < 126:
            header = struct.pack("!BB", first, 0x80 | length)
        elif length <= 0xFFFF:
            header = struct.pack("!BBH", first, 0x80 | 126, length)
        else:
            header = struct.pack("!BBQ", first, 0x80 | 127, length)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(header + mask + masked)

    def send_json(self, obj: Any) -> None:
        self.send_frame(0x1, json.dumps(obj).encode("utf-8"), fin=True)

    def send_ping(self, payload: bytes) -> None:
        self.send_frame(0x9, payload, fin=True)

    def recv_frame(self, timeout: float = 5.0) -> Tuple[int, bytes]:
        self.sock.settimeout(timeout)
        hdr = self._read_exact(2)
        opcode = hdr[0] & 0x0F
        length = hdr[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8))[0]
        payload = self._read_exact(length)
        return opcode, payload

    def recv_json(self, timeout: float = 5.0) -> Dict[str, Any]:
        opcode, payload = self.recv_frame(timeout=timeout)
        if opcode != 0x1:
            raise AssertionError(f"Expected text frame, got opcode {opcode}")
        return json.loads(payload.decode("utf-8"))

    def close(self) -> None:
        if self.status_code == 101:
            try:
                self.send_frame(0x8, struct.pack("!H", 1000))
            except OSError:
                pass
        try:
            self.sock.close()
        except OSError:
            pass


class BackendTestBase(unittest.TestCase):
    auth_required: bool = True
    auth_token: Optional[str] = "test-secret-token-1234"
    idle_threshold: float = 0.5

    def setUp(self) -> None:
        self._old_path = os.environ.get("PATH")
        stub_dir = _get_stub_cli_bin_dir()
        os.environ["PATH"] = f"{stub_dir}:{self._old_path or ''}"
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="orca_web_test_"))
        self.static_dir = self.tmp_dir / "static"
        self.static_dir.mkdir()
        (self.static_dir / "index.html").write_text("<html><body>Orca</body></html>", encoding="utf-8")
        (self.static_dir / "app.js").write_text("console.log('ok');", encoding="utf-8")
        (self.tmp_dir / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")

        self.db_path = str(self.tmp_dir / "orca.db")
        self.app = OrcaApp(
            db_path=self.db_path,
            static_dir=str(self.static_dir),
            auth_token=self.auth_token,
            auth_required=self.auth_required,
            use_tmux=False,
            idle_threshold=self.idle_threshold,
            quiet=True,
        )
        self.server = OrcaHTTPServer(("127.0.0.1", 0), self.app)
        self.host, self.port = self.server.server_address[:2]
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.app.close()
        self.thread.join(timeout=3.0)
        if self._old_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = self._old_path
        clear_cli_capability_cache()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def request(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        auth: bool = True,
    ) -> Tuple[int, Dict[str, str], Any]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
        req_headers = dict(headers or {})
        if auth and self.auth_required and self.auth_token and "X-Orca-Token" not in req_headers and "Cookie" not in req_headers:
            req_headers["X-Orca-Token"] = self.auth_token
        raw_body: Optional[bytes] = None
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        conn.request(method, path, body=raw_body, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        ctype = resp_headers.get("content-type", "")
        if "application/json" in ctype:
            parsed = json.loads(data.decode("utf-8"))
        else:
            parsed = data.decode("utf-8", errors="replace")
        return resp.status, resp_headers, parsed


class TestAuthAndSecurity(BackendTestBase):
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


class TestNoAuthMode(BackendTestBase):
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


class TestReposWorktreesAndGit(BackendTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.repo_dir = self.tmp_dir / "demo-repo"
        _init_git_repo(self.repo_dir)

    def test_repo_worktree_lifecycle_and_validation(self) -> None:
        status, _, body = self.request("POST", "/api/repos", body={"path": str(self.repo_dir)})
        self.assertEqual(status, 201)
        repo = body["repo"]
        repo_id = repo["id"]
        self.assertEqual(repo["name"], "demo-repo")
        self.assertEqual(repo["default_branch"], "main")
        self.assertEqual(len(repo["worktrees"]), 1)
        main_wt = repo["worktrees"][0]
        self.assertTrue(main_wt["is_main"])

        status, _, body_again = self.request("POST", "/api/repos", body={"path": str(self.repo_dir)})
        self.assertEqual(status, 201)
        self.assertEqual(body_again["repo"]["id"], repo_id)

        for bad_branch in ("-leading-dash", "feat..bad", "bad~name", "bad branch"):
            status, _, _ = self.request(
                "POST", f"/api/repos/{repo_id}/worktrees", body={"branch": bad_branch}
            )
            self.assertEqual(status, 400, f"Branch {bad_branch} should be rejected")

        status, _, wt_body = self.request(
            "POST", f"/api/repos/{repo_id}/worktrees", body={"branch": "feat/login"}
        )
        self.assertEqual(status, 201)
        wt = wt_body["worktree"]
        wt_path = Path(wt["path"])
        self.assertTrue(wt_path.is_dir())
        expected_parent = (self.repo_dir.resolve().parent / ".orca-worktrees" / "demo-repo").resolve()
        self.assertEqual(wt_path.parent.resolve(), expected_parent)
        self.assertEqual(wt["branch"], "feat/login")
        self.assertFalse(wt["is_main"])

        status, _, _ = self.request(
            "POST", f"/api/repos/{repo_id}/worktrees", body={"branch": "feat/login"}
        )
        self.assertEqual(status, 409)

        status, _, _ = self.request("DELETE", f"/api/worktrees/{main_wt['id']}")
        self.assertEqual(status, 400)

        status, _, list_body = self.request("GET", "/api/repos")
        self.assertEqual(status, 200)
        self.assertEqual(len(list_body["repos"][0]["worktrees"]), 2)

        status, _, _ = self.request("DELETE", f"/api/worktrees/{wt['id']}")
        self.assertEqual(status, 200)
        self.assertFalse(wt_path.exists())

        status, _, _ = self.request("DELETE", f"/api/repos/{repo_id}")
        self.assertEqual(status, 200)
        self.assertTrue(self.repo_dir.is_dir())

    def test_git_status_diff_stage_unstage_commit_and_path_traversal(self) -> None:
        _, _, reg = self.request("POST", "/api/repos", body={"path": str(self.repo_dir)})
        wt_id = reg["repo"]["worktrees"][0]["id"]

        (self.repo_dir / "app.py").write_text("line1\nline2_changed\nline3\nline4_added\n", encoding="utf-8")
        (self.repo_dir / "new_ai_file.py").write_text("def hello():\n    return 'orca'\n", encoding="utf-8")

        status, _, st = self.request("GET", f"/api/worktrees/{wt_id}/git/status")
        self.assertEqual(status, 200)
        self.assertEqual(st["branch"], "main")
        by_path = {f["path"]: f for f in st["files"]}
        self.assertIn("app.py", by_path)
        self.assertTrue(by_path["app.py"]["unstaged"])
        self.assertFalse(by_path["app.py"]["staged"])
        self.assertIn("new_ai_file.py", by_path)
        self.assertTrue(by_path["new_ai_file.py"]["untracked"])
        self.assertEqual(len(st["recent_commits"]), 1)

        status, _, diff = self.request("GET", f"/api/worktrees/{wt_id}/git/diff?staged=false")
        self.assertEqual(status, 200)
        diff_by_path = {f["path"]: f for f in diff["files"]}
        self.assertIn("app.py", diff_by_path)
        self.assertEqual(diff_by_path["app.py"]["status"], "modified")
        self.assertEqual(diff_by_path["app.py"]["additions"], 2)
        self.assertEqual(diff_by_path["app.py"]["deletions"], 1)
        hunk_lines = diff_by_path["app.py"]["hunks"][0]["lines"]
        self.assertTrue(any(l["type"] == "del" and l["content"] == "line2" and l["old_line"] == 2 for l in hunk_lines))
        self.assertTrue(any(l["type"] == "add" and l["content"] == "line2_changed" and l["new_line"] == 2 for l in hunk_lines))

        self.assertIn("new_ai_file.py", diff_by_path)
        self.assertEqual(diff_by_path["new_ai_file.py"]["status"], "untracked")
        self.assertEqual(diff_by_path["new_ai_file.py"]["additions"], 2)
        self.assertEqual(diff_by_path["new_ai_file.py"]["hunks"][0]["lines"][0]["content"], "def hello():")

        for bad_path in ("../secret.txt", "/etc/passwd"):
            status, _, _ = self.request("GET", f"/api/worktrees/{wt_id}/git/diff?path={bad_path}")
            self.assertEqual(status, 400)
            status, _, _ = self.request("POST", f"/api/worktrees/{wt_id}/git/stage", body={"path": bad_path})
            self.assertEqual(status, 400)

        status, _, _ = self.request("POST", f"/api/worktrees/{wt_id}/git/stage", body={"path": "app.py"})
        self.assertEqual(status, 200)

        status, _, staged_diff = self.request("GET", f"/api/worktrees/{wt_id}/git/diff?staged=true")
        self.assertEqual(status, 200)
        self.assertEqual([f["path"] for f in staged_diff["files"]], ["app.py"])

        status, _, unstaged_diff = self.request("GET", f"/api/worktrees/{wt_id}/git/diff?staged=false")
        self.assertEqual(status, 200)
        self.assertEqual([f["path"] for f in unstaged_diff["files"]], ["new_ai_file.py"])

        status, _, _ = self.request("POST", f"/api/worktrees/{wt_id}/git/unstage", body={"path": "app.py"})
        self.assertEqual(status, 200)
        status, _, staged_after = self.request("GET", f"/api/worktrees/{wt_id}/git/diff?staged=true")
        self.assertEqual(staged_after["files"], [])

        status, _, _ = self.request("POST", f"/api/worktrees/{wt_id}/git/stage", body={"all": True})
        self.assertEqual(status, 200)

        status, _, committed = self.request(
            "POST", f"/api/worktrees/{wt_id}/git/commit", body={"message": "feat: add ai output"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(committed["ok"])
        self.assertEqual(len(committed["commit_hash"]), 40)

        status, _, clean_status = self.request("GET", f"/api/worktrees/{wt_id}/git/status")
        self.assertEqual(status, 200)
        self.assertEqual(clean_status["files"], [])
        self.assertEqual(clean_status["recent_commits"][0]["subject"], "feat: add ai output")


class TestPtyWebSocket(BackendTestBase):
    idle_threshold = 0.4

    def setUp(self) -> None:
        super().setUp()
        self.repo_dir = self.tmp_dir / "pty-repo"
        _init_git_repo(self.repo_dir)
        _, _, reg = self.request("POST", "/api/repos", body={"path": str(self.repo_dir)})
        self.wt_id = reg["repo"]["worktrees"][0]["id"]

    def _collect_output_until(self, ws: RawWSClient, needle: str, timeout: float = 5.0) -> str:
        deadline = time.monotonic() + timeout
        collected = bytearray()
        while time.monotonic() < deadline:
            remaining = max(0.1, deadline - time.monotonic())
            try:
                msg = ws.recv_json(timeout=remaining)
            except socket.timeout:
                break
            if msg.get("type") == "output":
                collected.extend(base64.b64decode(msg["data"]))
                if needle.encode("utf-8") in collected:
                    return collected.decode("utf-8", errors="replace")
        return collected.decode("utf-8", errors="replace")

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

                out = self._collect_output_until(ws_sess, "ORCA_PTY_OK", timeout=5.0)
                self.assertIn("ORCA_PTY_OK", out)

                ws_sess.send_json({"type": "resize", "cols": 92, "rows": 31})
                time.sleep(0.1)
                ws_sess.send_json({"type": "input", "data": "stty size\n"})
                size_out = self._collect_output_until(ws_sess, "31 92", timeout=5.0)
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
                    replay_out = self._collect_output_until(ws_replay, "ORCA_PTY_OK", timeout=3.0)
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
            direct_out = self._collect_output_until(ws, "DIRECT_INPUT_CHECK", timeout=5.0)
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
                out = self._collect_output_until(ws_prompt, "Y" * 50, timeout=3.0)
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
        from orca_web.pty_manager import _looks_like_needs_input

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
                out = self._collect_output_until(ws_shell, "Continue? [Y/n]", timeout=3.0)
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
        self.assertEqual(ctrl_no_parent.get("ORCA_WEB_URL"), f"http://{self.host}:{self.port}")
        self.assertNotIn("ORCA_WEB_PARENT_SESSION_ID", ctrl_no_parent)
        ctrl_with_parent = self.app.build_agent_control_env("s1", "w1", "parent-99")
        self.assertEqual(ctrl_with_parent.get("ORCA_WEB_PARENT_SESSION_ID"), "parent-99")

        from unittest.mock import patch

        with patch("orca_web.git_service.get_dirty_count", side_effect=AssertionError("should not run")) as mock_dirty:
            st_fast, _, fast_repos = self.request("GET", "/api/repos?include_git_status=false")
            self.assertEqual(st_fast, 200)
            self.assertEqual(len(fast_repos["repos"]), 1)
            self.assertEqual(fast_repos["repos"][0]["worktrees"][0]["dirty_count"], 0)
            mock_dirty.assert_not_called()

        with patch("orca_web.git_service.get_dirty_count", return_value=3) as mock_dirty_full:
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
        self.assertNotIn("ORCA_WEB_TOKEN", created["session"]["env_overrides_json"])
        ws = RawWSClient(self.host, self.port, f"/ws/sessions/{sid}?token={self.auth_token}")
        try:
            ws.send_json(
                {
                    "type": "input",
                    "data": "printf 'URL=[%s] SID=[%s] TOK=[%s] %s%s\\n' \"$ORCA_WEB_URL\" \"$ORCA_WEB_SESSION_ID\" \"$ORCA_WEB_TOKEN\" \"PTY_\" \"DONE\"\n",
                }
            )
            out = self._collect_output_until(ws, "PTY_DONE", timeout=5.0)
            self.assertIn("URL=[] SID=[] TOK=[] PTY_DONE", out)
            ws.send_json({"type": "input", "data": "exit\n"})
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")


class TestSecurityAndHardening(BackendTestBase):
    def _raw_http_request(
        self,
        method: str,
        path: str,
        raw_body: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
        auth: bool = True,
    ) -> Tuple[int, Dict[str, str], Any]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
        req_headers = dict(headers or {})
        if auth and self.auth_required and self.auth_token and "X-Orca-Token" not in req_headers:
            req_headers["X-Orca-Token"] = self.auth_token
        conn.request(method, path, body=raw_body, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        ctype = resp_headers.get("content-type", "")
        parsed = json.loads(data.decode("utf-8")) if "application/json" in ctype else data.decode("utf-8", errors="replace")
        return resp.status, resp_headers, parsed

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
                status, _, _ = self._raw_http_request(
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
            status, _, _ = self._raw_http_request(
                "POST",
                "/api/auth/login",
                raw_body=json.dumps({"token": self.auth_token}).encode("utf-8"),
                headers=bad_headers,
                auth=False,
            )
            self.assertEqual(status, 415)

        status, _, body = self._raw_http_request(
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
        _init_git_repo(repo_dir)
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
        cli_path = Path(__file__).resolve().parent.parent / "orca_web.py"
        spec = importlib.util.spec_from_file_location("orca_web_cli_mod", str(cli_path))
        assert spec is not None and spec.loader is not None
        cli_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli_mod)

        token_file = self.tmp_dir / "auth.token"
        token_file.write_text("file-token-abc\n", encoding="utf-8")
        args_file = cli_mod.build_parser().parse_args(["--token-file", str(token_file)])
        self.assertEqual(cli_mod.resolve_auth_token(args_file), "file-token-abc")

        args_flag = cli_mod.build_parser().parse_args(["--token", "cli-token-def"])
        self.assertEqual(cli_mod.resolve_auth_token(args_flag), "cli-token-def")


class TestWebSocketPtyStoreAndGitFixes(BackendTestBase):
    idle_threshold = 0.4

    def setUp(self) -> None:
        super().setUp()
        self.repo_dir = self.tmp_dir / "fixes-repo"
        _init_git_repo(self.repo_dir)

    def _collect_until(self, ws: RawWSClient, needle: str, timeout: float = 5.0) -> str:
        deadline = time.monotonic() + timeout
        collected = bytearray()
        while time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            try:
                msg = ws.recv_json(timeout=remaining)
            except (socket.timeout, EOFError):
                break
            if msg.get("type") == "output":
                collected.extend(base64.b64decode(msg["data"]))
                if needle.encode("utf-8") in collected:
                    return collected.decode("utf-8", errors="replace")
        return collected.decode("utf-8", errors="replace")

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

    def test_sqlite_sync_worktrees_atomic_rollback(self) -> None:
        store = Store(str(self.tmp_dir / "tx.db"))
        try:
            repo = store.upsert_repo("demo", "/tmp/demo-tx", "main")
            store.create_worktree_record(repo.id, "main", "/tmp/demo-tx", "main", is_main=True)
            store.create_worktree_record(repo.id, "wt1", "/tmp/demo-tx-wt1", "feat1", is_main=False)

            bad_batch = [
                {"name": "main", "path": "/tmp/demo-tx", "branch": "main-updated", "is_main": True},
                {"name": "wt-new", "path": "/tmp/demo-tx-new", "branch": "feat-new", "is_main": False},
                {"name": "wt-bad", "path": None, "branch": "broken", "is_main": False},
            ]
            with self.assertRaises(Exception):
                store.sync_worktrees(repo.id, bad_batch)

            wts = store.list_worktrees(repo.id)
            self.assertEqual({w.path: w.branch for w in wts}, {"/tmp/demo-tx": "main", "/tmp/demo-tx-wt1": "feat1"})
        finally:
            store.close()

    def test_dirty_worktree_delete_preserves_live_agent_until_forced(self) -> None:
        _, _, reg = self.request("POST", "/api/repos", body={"path": str(self.repo_dir)})
        repo_id = reg["repo"]["id"]
        status, _, wt_body = self.request(
            "POST", f"/api/repos/{repo_id}/worktrees", body={"branch": "feat/dirty-guard"}
        )
        self.assertEqual(status, 201)
        wt = wt_body["worktree"]
        wt_id = wt["id"]
        wt_path = Path(wt["path"])

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={
                "worktree_id": wt_id,
                "agent_type": "custom",
                "command": "/usr/bin/python3 -u -c 'import sys\nfor line in sys.stdin:\n    print(line, end=\"\", flush=True)'",
                "title": "Protected Agent",
            },
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        (wt_path / "uncommitted.txt").write_text("wip work\n", encoding="utf-8")

        status, _, _ = self.request("DELETE", f"/api/worktrees/{wt_id}?force=false")
        self.assertEqual(status, 400)
        self.assertTrue(wt_path.is_dir())
        live = self.app.pty_manager.get(sid)
        self.assertIsNotNone(live)
        assert live is not None
        self.assertIsNone(live.proc.poll())

        ws = RawWSClient(self.host, self.port, f"/ws/sessions/{sid}?token={self.auth_token}")
        try:
            ws.send_json({"type": "input", "data": "echo STILL_ALIVE\r"})
            out = self._collect_until(ws, "STILL_ALIVE", timeout=4.0)
            self.assertIn("STILL_ALIVE", out)
        finally:
            ws.close()

        status, _, _ = self.request("DELETE", f"/api/worktrees/{wt_id}?force=true")
        self.assertEqual(status, 200)
        self.assertFalse(wt_path.exists())
        self.assertIsNone(self.app.pty_manager.get(sid))

    def test_post_session_db_failure_cleans_up_pty(self) -> None:
        _, _, reg = self.request("POST", "/api/repos", body={"path": str(self.repo_dir)})
        wt_id = reg["repo"]["worktrees"][0]["id"]

        with mock.patch.object(self.app.store, "create_session", side_effect=RuntimeError("db failure")):
            status, _, _ = self.request(
                "POST",
                "/api/sessions",
                body={
                    "worktree_id": wt_id,
                    "agent_type": "custom",
                    "command": "/bin/sh",
                },
            )
        self.assertEqual(status, 500)
        self.assertEqual(len(self.app.pty_manager._sessions), 0)

    def test_pty_subscribe_ordering_and_no_stale_status_over_exited(self) -> None:
        _, _, reg = self.request("POST", "/api/repos", body={"path": str(self.repo_dir)})
        wt_id = reg["repo"]["worktrees"][0]["id"]
        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={
                "worktree_id": wt_id,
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
        _, _, reg = self.request("POST", "/api/repos", body={"path": str(self.repo_dir)})
        wt_id = reg["repo"]["worktrees"][0]["id"]

        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={
                "worktree_id": wt_id,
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
            out = self._collect_until(ws, "READY", timeout=4.0)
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

        _, _, reg = self.request("POST", "/api/repos", body={"path": str(self.repo_dir)})
        wt_id = reg["repo"]["worktrees"][0]["id"]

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
                "worktree_id": wt_id,
                "agent_type": "custom",
                "command": f"/usr/bin/python3 {reader_script}",
            },
        )
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        ws = RawWSClient(self.host, self.port, f"/ws/sessions/{sid}?token={self.auth_token}")
        try:
            self.assertIn("RAW_READY", self._collect_until(ws, "RAW_READY", timeout=4.0))

            status, _, _ = self.request(
                "POST", f"/api/sessions/{sid}/input", body={"text": "run_me", "submit": True}
            )
            self.assertEqual(status, 200)
            out1 = self._collect_until(ws, "b'run_me\\r'", timeout=4.0)
            self.assertIn("b'run_me\\r'", out1)

            status, _, _ = self.request(
                "POST", f"/api/sessions/{sid}/input", body={"text": "alpha\nbeta", "submit": False}
            )
            self.assertEqual(status, 200)
            expected_unsubmitted = repr(f"{BRACKETED_PASTE_START}alpha\nbeta{BRACKETED_PASTE_END}".encode("utf-8"))
            out2 = self._collect_until(ws, expected_unsubmitted, timeout=4.0)
            self.assertIn(expected_unsubmitted, out2)

            status, _, _ = self.request(
                "POST", f"/api/sessions/{sid}/input", body={"text": "one\ntwo", "submit": True}
            )
            self.assertEqual(status, 200)
            expected_submitted = repr(f"{BRACKETED_PASTE_START}one\ntwo{BRACKETED_PASTE_END}\r".encode("utf-8"))
            out3 = self._collect_until(ws, expected_submitted, timeout=4.0)
            self.assertIn(expected_submitted, out3)
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_ws_resize_rejects_booleans_and_accepts_integers(self) -> None:
        _, _, reg = self.request("POST", "/api/repos", body={"path": str(self.repo_dir)})
        wt_id = reg["repo"]["worktrees"][0]["id"]
        status, _, created = self.request(
            "POST",
            "/api/sessions",
            body={
                "worktree_id": wt_id,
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
            out_unchanged = self._collect_until(ws, "26 84", timeout=4.0)
            self.assertIn("26 84", out_unchanged)
            if "$" not in out_unchanged.split("26 84", 1)[1]:
                self._collect_until(ws, "$", timeout=2.0)

            ws.send_json({"type": "resize", "cols": 100, "rows": 33})
            time.sleep(0.1)
            ws.send_json({"type": "input", "data": "stty size\r"})
            out_changed = self._collect_until(ws, "33 100", timeout=4.0)
            self.assertIn("33 100", out_changed)
            ws.send_json({"type": "input", "data": "exit\r"})
        finally:
            ws.close()
            self.request("DELETE", f"/api/sessions/{sid}")

    def test_binary_diff_filename_with_spaces(self) -> None:
        raw_diff = (
            "diff --git a/assets/my logo.png b/assets/my logo.png\n"
            "index 1111111..2222222 100644\n"
            "Binary files a/assets/my logo.png and b/assets/my logo.png differ\n"
        )
        parsed = git_service._parse_unified_diff(raw_diff)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["path"], "assets/my logo.png")

        _, _, reg = self.request("POST", "/api/repos", body={"path": str(self.repo_dir)})
        wt_id = reg["repo"]["worktrees"][0]["id"]
        bin_dir = self.repo_dir / "assets"
        bin_dir.mkdir()
        bin_file = bin_dir / "my logo.png"
        bin_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x01")
        subprocess.run(["git", "add", "assets/my logo.png"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "commit", "-m", "add binary"], cwd=str(self.repo_dir), check=True, capture_output=True)
        bin_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x02")

        status, _, diff = self.request("GET", f"/api/worktrees/{wt_id}/git/diff?staged=false")
        self.assertEqual(status, 200)
        self.assertEqual([f["path"] for f in diff["files"]], ["assets/my logo.png"])

    def test_diff_handles_unicode_separators_crlf_and_user_diff_config(self) -> None:
        special = self.repo_dir / "special.py"
        special.write_text(
            "alpha = 'a\u2028b'\nbeta = 'old'\ngamma = 'c\x0cd'\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "special.py"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "commit", "-m", "add special"], cwd=str(self.repo_dir), check=True, capture_output=True)

        special.write_text(
            "alpha = 'a\u2028b'\nbeta = 'new\u2028+frag\x0c-tail'\ngamma = 'c\x0cd'\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "config", "diff.noprefix", "true"], cwd=str(self.repo_dir), check=True)
        subprocess.run(["git", "config", "diff.external", "/bin/false"], cwd=str(self.repo_dir), check=True)

        expected_lines = [
            {"type": "context", "old_line": 1, "new_line": 1, "content": "alpha = 'a\u2028b'"},
            {"type": "del", "old_line": 2, "new_line": None, "content": "beta = 'old'"},
            {"type": "add", "old_line": None, "new_line": 2, "content": "beta = 'new\u2028+frag\x0c-tail'"},
            {"type": "context", "old_line": 3, "new_line": 3, "content": "gamma = 'c\x0cd'"},
        ]

        unstaged = git_service.get_diff(str(self.repo_dir), staged=False)
        self.assertEqual([f["path"] for f in unstaged["files"]], ["special.py"])
        entry = unstaged["files"][0]
        self.assertEqual(entry["status"], "modified")
        self.assertEqual(entry["additions"], 1)
        self.assertEqual(entry["deletions"], 1)
        self.assertEqual(len(entry["hunks"]), 1)
        self.assertEqual(entry["hunks"][0]["lines"], expected_lines)

        subprocess.run(["git", "add", "special.py"], cwd=str(self.repo_dir), check=True)
        staged = git_service.get_diff(str(self.repo_dir), staged=True)
        self.assertEqual([f["path"] for f in staged["files"]], ["special.py"])
        self.assertEqual(staged["files"][0]["hunks"][0]["lines"], expected_lines)

        crlf_parsed = git_service._parse_unified_diff(
            "diff --git a/crlf.txt b/crlf.txt\r\n"
            "--- a/crlf.txt\r\n"
            "+++ b/crlf.txt\r\n"
            "@@ -1 +1 @@\r\n"
            "-old\r\n"
            "+new\rinner\r\n"
        )
        self.assertEqual(len(crlf_parsed), 1)
        self.assertEqual(crlf_parsed[0]["path"], "crlf.txt")
        self.assertEqual(
            crlf_parsed[0]["hunks"][0]["lines"],
            [
                {"type": "del", "old_line": 1, "new_line": None, "content": "old"},
                {"type": "add", "old_line": None, "new_line": 1, "content": "new\rinner"},
            ],
        )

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
                out = self._collect_until(ws, f"REATTACHED_{tmux_name}", timeout=4.0)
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

    def test_untracked_diff_bounded_read_null_worktree_name_and_chunked_close(self) -> None:
        repo_dir = self.tmp_dir / "bounded_repo"
        _init_git_repo(repo_dir)
        big_file = repo_dir / "big_untracked.txt"
        big_file.write_bytes((b"a" * 99 + b"\n") * 6000)

        with mock.patch.object(Path, "read_bytes", side_effect=AssertionError("must not call read_bytes")):
            diff = git_service.get_diff(str(repo_dir), path="big_untracked.txt", staged=False)
        self.assertEqual(len(diff["files"]), 1)
        entry = diff["files"][0]
        self.assertEqual(entry["status"], "untracked")
        self.assertEqual(entry["hunks"][0]["lines"][-1]["content"], "... (truncated)")

        with self.assertRaises(ValidationError):
            git_service.create_worktree(str(repo_dir), "feat/null-name", name="bad\x00name")

        sample = repo_dir / "sample.txt"
        sample.write_text("hello\n", encoding="utf-8")
        with mock.patch("builtins.open", side_effect=PermissionError("denied")):
            with self.assertRaises(ValidationError) as read_ctx:
                file_service.read_file(str(repo_dir), "sample.txt")
        self.assertEqual(read_ctx.exception.status_code, 400)

        with mock.patch("orca_web.file_service.tempfile.NamedTemporaryFile", side_effect=PermissionError("ro")):
            with self.assertRaises(ValidationError) as write_ctx:
                file_service.write_file(str(repo_dir), "sample.txt", "updated")
        self.assertEqual(write_ctx.exception.status_code, 400)

        app = OrcaApp(
            db_path=":memory:",
            static_dir=str(self.static_dir),
            auth_token="tok-chunked",
            use_tmux=False,
            quiet=True,
        )
        srv = OrcaHTTPServer(("127.0.0.1", 0), app)
        host, port = srv.server_address[:2]
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        try:
            sock = socket.create_connection((host, port), timeout=5)
            try:
                raw_req = (
                    f"POST /api/auth/login HTTP/1.1\r\n"
                    f"Host: {host}:{port}\r\n"
                    f"Transfer-Encoding: chunked\r\n"
                    f"Content-Type: application/json\r\n"
                    f"\r\n"
                    f"0\r\n\r\n"
                ).encode("ascii")
                sock.sendall(raw_req)
                sock.settimeout(3.0)
                chunks: List[bytes] = []
                while True:
                    data = sock.recv(4096)
                    if not data:
                        break
                    chunks.append(data)
                raw_resp = b"".join(chunks).decode("latin1")
                head = raw_resp.split("\r\n\r\n", 1)[0].lower()
                self.assertIn("connection: close", head)
            finally:
                sock.close()
        finally:
            srv.shutdown()
            srv.server_close()
            app.close()
            t.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
