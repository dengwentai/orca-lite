from __future__ import annotations

from pathlib import Path
import socket
import subprocess
import threading
import unittest
from typing import List
from unittest import mock

from orca_lite import file_service, git_service
from orca_lite.app import OrcaApp
from orca_lite.chat.common import derive_session_title
from orca_lite.models import ValidationError
from orca_lite.server import OrcaHTTPServer
from orca_lite.store import Store

from tests.helpers import OrcaTestBase, RawWSClient, create_legacy_v1_db, init_git_repo


class TestReposWorktreesAndGit(OrcaTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.repo_dir = self.tmp_dir / "demo-repo"
        init_git_repo(self.repo_dir)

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
            out = self.collect_output_until(ws, "STILL_ALIVE", timeout=4.0)
            self.assertIn("STILL_ALIVE", out)
        finally:
            ws.close()

        status, _, _ = self.request("DELETE", f"/api/worktrees/{wt_id}?force=true")
        self.assertEqual(status, 200)
        self.assertFalse(wt_path.exists())
        self.assertIsNone(self.app.pty_manager.get(sid))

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

    def test_untracked_diff_bounded_read_null_worktree_name_and_chunked_close(self) -> None:
        repo_dir = self.tmp_dir / "bounded_repo"
        init_git_repo(repo_dir)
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

        with mock.patch("orca_lite.file_service.tempfile.NamedTemporaryFile", side_effect=PermissionError("ro")):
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

    def test_idempotent_v1_to_v2_sqlite_migration_and_title_derivation(self) -> None:
        self.assertEqual(derive_session_title("@src/app.py   Fix\n  auth   bug"), "Fix auth bug")
        long_title = derive_session_title("Implement comprehensive multi-worktree structured chat streaming protocol for enterprise")
        self.assertLessEqual(len(long_title), 56)
        self.assertTrue(long_title.endswith("…"))

        legacy_db = self.tmp_dir / "legacy_v1.db"
        create_legacy_v1_db(
            legacy_db,
            include_diff_notes=True,
            seed_sql="""
            INSERT INTO repos VALUES ('r1', 'demo', '/tmp/demo', 'main', '2026-01-01T00:00:00Z');
            INSERT INTO worktrees VALUES ('w1', 'r1', 'main', '/tmp/demo', 'main', 1, '2026-01-01T00:00:00Z');
            INSERT INTO sessions VALUES ('s1', 'w1', 'Old Shell', 'shell', '/bin/sh', '/tmp/demo', NULL, '{}', '2026-01-01T00:00:00Z');
            INSERT INTO diff_notes VALUES ('n1', 'w1', 'app.py', 1, 'new', 'legacy note', 'open', '2026-01-01T00:00:00Z');
            """,
        )

        store1 = Store(str(legacy_db))
        try:
            tables = {
                row["name"]
                for row in store1._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            self.assertNotIn("diff_notes", tables)
            self.assertIn("app_settings", tables)
            self.assertEqual(store1.get_setting("orca_ctl_enabled", "1"), "1")
            store1.set_setting("orca_ctl_enabled", "0")
            self.assertEqual(store1.get_setting("orca_ctl_enabled", "1"), "0")
            migrated = store1.get_session("s1")
            self.assertIsNotNone(migrated)
            assert migrated is not None
            self.assertEqual(migrated.mode, "terminal")
            self.assertEqual(migrated.permission_mode, "full")
            self.assertEqual(migrated.title_source, "default")
            self.assertEqual(migrated.updated_at, "2026-01-01T00:00:00Z")
            self.assertEqual(migrated.parent_session_id, "")

            msg = store1.append_chat_message("s1", "user", "text", "hello migrated")
            self.assertEqual(msg.seq, 1)
            self.assertEqual(len(store1.list_chat_messages("s1")), 1)
        finally:
            store1.close()

        store2 = Store(str(legacy_db))
        try:
            self.assertEqual(len(store2.list_chat_messages("s1")), 1)
            updated = store2.update_session("s1", title="Renamed Legacy", title_source="user")
            self.assertIsNotNone(updated)
            assert updated is not None
            self.assertEqual(updated.title, "Renamed Legacy")
        finally:
            store2.close()


if __name__ == "__main__":
    unittest.main()
