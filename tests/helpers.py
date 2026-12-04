from __future__ import annotations

import atexit
import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import sqlite3
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from typing import Any, Dict, List, Optional, Tuple

from orca_lite.app import OrcaApp
from orca_lite.chat.discovery import clear_cli_capability_cache
from orca_lite.server import OrcaHTTPServer


_TEMPLATE_GIT_REPO: Optional[Path] = None
_STUB_CLI_BIN_DIR: Optional[Path] = None
_EXEC_CACHE_DIR: Optional[Path] = None
_PY_LAUNCHER: Optional[Path] = None

SAMPLE_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)
SAMPLE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
SAMPLE_WEBP = b"RIFF\x1a\x00\x00\x00WEBPVP8 \x0e\x00\x00\x000\x01\x00\x9d\x01*\x01\x00\x01\x00\x00"
SAMPLE_GIF = b"GIF89a\x01\x00\x01\x00\x00\x00\x00;"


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


def init_git_repo(repo_dir: Path) -> None:
    shutil.copytree(_get_template_git_repo(), repo_dir, dirs_exist_ok=True)


def _get_exec_cache_dir() -> Path:
    global _EXEC_CACHE_DIR
    if _EXEC_CACHE_DIR is None or not _EXEC_CACHE_DIR.is_dir():
        _EXEC_CACHE_DIR = Path(tempfile.mkdtemp(prefix="orca_exec_cache_"))
        atexit.register(shutil.rmtree, _EXEC_CACHE_DIR, True)
    return _EXEC_CACHE_DIR


def _get_py_launcher() -> Path:
    global _PY_LAUNCHER
    if _PY_LAUNCHER is None or not _PY_LAUNCHER.is_file():
        launcher = _get_exec_cache_dir() / "py_launcher"
        launcher.write_text(
            "#!/usr/bin/python3\n"
            "import os, runpy, sys\n"
            "target = os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), '.' + os.path.basename(sys.argv[0]) + '.py')\n"
            "runpy.run_path(target, run_name='__main__')\n",
            encoding="utf-8",
        )
        os.chmod(launcher, 0o755)
        _PY_LAUNCHER = launcher
    return _PY_LAUNCHER


def write_executable(path: Path, content: str) -> None:
    if content.startswith("#!/usr/bin/python3\n") or content.startswith("#!/usr/bin/env python3\n"):
        payload_path = path.with_name(f".{path.name}.py")
        payload_path.write_text(content, encoding="utf-8")
        if path.exists() or path.is_symlink():
            path.unlink()
        path.symlink_to(_get_py_launcher())
        return
    cache_dir = _get_exec_cache_dir()
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:24]
    cached = cache_dir / f"mock_{digest}"
    if not cached.exists():
        cached.write_text(content, encoding="utf-8")
        os.chmod(cached, 0o755)
    if path.exists() or path.is_symlink():
        path.unlink()
    path.symlink_to(cached)


def create_legacy_v1_db(
    db_path: Path,
    *,
    include_diff_notes: bool = True,
    extra_session_columns: str = "",
    seed_sql: str = "",
) -> None:
    diff_notes_sql = (
        """
        CREATE TABLE diff_notes (
            id TEXT PRIMARY KEY,
            worktree_id TEXT NOT NULL REFERENCES worktrees(id) ON DELETE CASCADE,
            file_path TEXT NOT NULL,
            line_number INTEGER NOT NULL,
            side TEXT NOT NULL,
            body TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL
        );
        """
        if include_diff_notes
        else ""
    )
    extra_cols = f",\n{extra_session_columns}" if extra_session_columns else ""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            f"""
            CREATE TABLE repos (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                path TEXT NOT NULL UNIQUE,
                default_branch TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE worktrees (
                id TEXT PRIMARY KEY,
                repo_id TEXT NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                path TEXT NOT NULL UNIQUE,
                branch TEXT NOT NULL,
                is_main INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                worktree_id TEXT NOT NULL REFERENCES worktrees(id) ON DELETE CASCADE,
                title TEXT NOT NULL,
                agent_type TEXT NOT NULL,
                command TEXT NOT NULL,
                cwd TEXT NOT NULL,
                tmux_session TEXT,
                env_overrides_json TEXT NOT NULL DEFAULT '{{}}',
                created_at TEXT NOT NULL{extra_cols}
            );
            {diff_notes_sql}
            {seed_sql}
            """
        )
        conn.commit()
    finally:
        conn.close()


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


class OrcaTestBase(unittest.TestCase):
    auth_required: bool = True
    auth_token: Optional[str] = "test-secret-token-1234"
    idle_threshold: float = 0.5
    setup_repo: bool = False
    isolate_cli_env: bool = False

    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="orca_lite_test_"))
        self.static_dir = self.tmp_dir / "static"
        self.static_dir.mkdir()
        (self.static_dir / "index.html").write_text("<html><body>Orca</body></html>", encoding="utf-8")
        (self.static_dir / "app.js").write_text("console.log('ok');", encoding="utf-8")
        (self.tmp_dir / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")

        self._old_env: Optional[Dict[str, str]] = None
        self._old_path: Optional[str] = None
        if self.isolate_cli_env:
            self.fake_bin = self.tmp_dir / "fake_bin"
            self.fake_bin.mkdir()
            self.fake_home = self.tmp_dir / "fake_home"
            self.fake_home.mkdir()
            self._old_env = os.environ.copy()
            os.environ["PATH"] = f"{self.fake_bin}:{self._old_env.get('PATH', '')}"
            os.environ["HOME"] = str(self.fake_home)
        else:
            self._old_path = os.environ.get("PATH")
            stub_dir = _get_stub_cli_bin_dir()
            os.environ["PATH"] = f"{stub_dir}:{self._old_path or ''}"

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

        if self.setup_repo:
            self.repo_dir = self.tmp_dir / "demo-repo"
            init_git_repo(self.repo_dir)
            status, _, reg = self.request("POST", "/api/repos", body={"path": str(self.repo_dir)})
            self.assertEqual(status, 201)
            self.repo_id = reg["repo"]["id"]
            self.wt_id = reg["repo"]["worktrees"][0]["id"]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.app.close()
        self.thread.join(timeout=3.0)
        if self._old_env is not None:
            os.environ.clear()
            os.environ.update(self._old_env)
        elif self._old_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = self._old_path
        clear_cli_capability_cache()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def raw_http_request(
        self,
        method: str,
        path: str,
        raw_body: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
        auth: bool = True,
    ) -> Tuple[int, Dict[str, str], Any]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
        req_headers = dict(headers or {})
        if (
            auth
            and self.auth_required
            and self.auth_token
            and "X-Orca-Token" not in req_headers
            and "Cookie" not in req_headers
        ):
            req_headers["X-Orca-Token"] = self.auth_token
        conn.request(method, path, body=raw_body, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        ctype = resp_headers.get("content-type", "")
        parsed = json.loads(data.decode("utf-8")) if "application/json" in ctype else data.decode("utf-8", errors="replace")
        return resp.status, resp_headers, parsed

    def request(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        auth: bool = True,
    ) -> Tuple[int, Dict[str, str], Any]:
        req_headers = dict(headers or {})
        raw_body: Optional[bytes] = None
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        return self.raw_http_request(method, path, raw_body=raw_body, headers=req_headers, auth=auth)

    def request_bytes(
        self,
        method: str,
        path: str,
        headers: Optional[Dict[str, str]] = None,
        auth: bool = True,
    ) -> Tuple[int, Dict[str, str], bytes]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
        req_headers = dict(headers or {})
        if (
            auth
            and self.auth_required
            and self.auth_token
            and "X-Orca-Token" not in req_headers
            and "Cookie" not in req_headers
        ):
            req_headers["X-Orca-Token"] = self.auth_token
        conn.request(method, path, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, resp_headers, data

    def collect_output_until(self, ws: RawWSClient, needle: str, timeout: float = 5.0) -> str:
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

    def drain_until(
        self,
        ws: RawWSClient,
        predicate: Any,
        timeout: float = 6.0,
    ) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = max(0.05, min(0.5, deadline - time.monotonic()))
            try:
                msg = ws.recv_json(timeout=remaining)
            except socket.timeout:
                continue
            events.append(msg)
            if predicate(msg, events):
                break
        return events


class ChatTestBase(OrcaTestBase):
    auth_token: Optional[str] = "v2-secret-token-5678"
    setup_repo: bool = True
    isolate_cli_env: bool = True
