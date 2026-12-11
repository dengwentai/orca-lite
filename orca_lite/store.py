from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar

from .models import (
    Attachment,
    ChatMessage,
    PermissionMode,
    Repo,
    SessionMode,
    SessionRecord,
    ValidationError,
    Worktree,
    new_id as _new_id,
    normalize_permission_mode,
    utc_now_iso,
)

_T = TypeVar("_T")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS repos (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    default_branch TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS worktrees (
    id TEXT PRIMARY KEY,
    repo_id TEXT NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    branch TEXT NOT NULL,
    is_main INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    worktree_id TEXT NOT NULL REFERENCES worktrees(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    agent_type TEXT NOT NULL,
    command TEXT NOT NULL,
    cwd TEXT NOT NULL,
    tmux_session TEXT,
    env_overrides_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'terminal',
    provider_session_id TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    reasoning_effort TEXT NOT NULL DEFAULT '',
    permission_mode TEXT NOT NULL DEFAULT 'full',
    title_source TEXT NOT NULL DEFAULT 'default',
    updated_at TEXT NOT NULL DEFAULT '',
    resolved_model TEXT NOT NULL DEFAULT '',
    fork_parent_session_id TEXT NOT NULL DEFAULT '',
    pending_fork_session_id TEXT NOT NULL DEFAULT '',
    pending_fork_resume_at TEXT NOT NULL DEFAULT '',
    pending_resume_at TEXT NOT NULL DEFAULT '',
    archived INTEGER NOT NULL DEFAULT 0,
    parent_session_id TEXT NOT NULL DEFAULT '',
    aside_anchor_session_id TEXT NOT NULL DEFAULT '',
    aside_anchor_message_id TEXT NOT NULL DEFAULT '',
    aside_quote TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'done',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chat_messages_session_seq
    ON chat_messages(session_id, seq);

CREATE TABLE IF NOT EXISTS attachments (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    media_type TEXT NOT NULL,
    size INTEGER NOT NULL,
    disk_path TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_attachments_session_created
    ON attachments(session_id, created_at);
"""

_SESSION_V2_COLUMNS = (
    ("mode", "TEXT NOT NULL DEFAULT 'terminal'"),
    ("provider_session_id", "TEXT NOT NULL DEFAULT ''"),
    ("model", "TEXT NOT NULL DEFAULT ''"),
    ("reasoning_effort", "TEXT NOT NULL DEFAULT ''"),
    ("permission_mode", "TEXT NOT NULL DEFAULT 'full'"),
    ("title_source", "TEXT NOT NULL DEFAULT 'default'"),
    ("updated_at", "TEXT NOT NULL DEFAULT ''"),
    ("resolved_model", "TEXT NOT NULL DEFAULT ''"),
    ("fork_parent_session_id", "TEXT NOT NULL DEFAULT ''"),
    ("pending_fork_session_id", "TEXT NOT NULL DEFAULT ''"),
    ("pending_fork_resume_at", "TEXT NOT NULL DEFAULT ''"),
    ("pending_resume_at", "TEXT NOT NULL DEFAULT ''"),
    ("archived", "INTEGER NOT NULL DEFAULT 0"),
    ("parent_session_id", "TEXT NOT NULL DEFAULT ''"),
    ("aside_anchor_session_id", "TEXT NOT NULL DEFAULT ''"),
    ("aside_anchor_message_id", "TEXT NOT NULL DEFAULT ''"),
    ("aside_quote", "TEXT NOT NULL DEFAULT ''"),
)

_UPDATABLE_SESSION_FIELDS = frozenset(
    {
        "title",
        "mode",
        "provider_session_id",
        "model",
        "resolved_model",
        "reasoning_effort",
        "permission_mode",
        "title_source",
        "updated_at",
        "command",
        "tmux_session",
        "fork_parent_session_id",
        "pending_fork_session_id",
        "pending_fork_resume_at",
        "pending_resume_at",
        "archived",
    }
)


def _row_to_repo(row: sqlite3.Row) -> Repo:
    return Repo(
        id=row["id"],
        name=row["name"],
        path=row["path"],
        default_branch=row["default_branch"],
        created_at=row["created_at"],
    )


def _row_to_worktree(row: sqlite3.Row) -> Worktree:
    return Worktree(
        id=row["id"],
        repo_id=row["repo_id"],
        name=row["name"],
        path=row["path"],
        branch=row["branch"],
        is_main=bool(row["is_main"]),
        created_at=row["created_at"],
    )


def _row_to_session(row: sqlite3.Row) -> SessionRecord:
    created_at = row["created_at"]
    try:
        permission_mode = normalize_permission_mode(row["permission_mode"])
    except ValidationError:
        permission_mode = PermissionMode.FULL.value
    return SessionRecord(
        id=row["id"],
        worktree_id=row["worktree_id"],
        title=row["title"],
        agent_type=row["agent_type"],
        command=row["command"],
        cwd=row["cwd"],
        tmux_session=row["tmux_session"],
        env_overrides_json=row["env_overrides_json"],
        created_at=created_at,
        mode=row["mode"] or SessionMode.TERMINAL.value,
        provider_session_id=row["provider_session_id"] or "",
        model=row["model"] or "",
        reasoning_effort=row["reasoning_effort"] or "",
        permission_mode=permission_mode,
        title_source=row["title_source"] or "default",
        updated_at=row["updated_at"] or created_at,
        resolved_model=row["resolved_model"] or "",
        fork_parent_session_id=row["fork_parent_session_id"] or "",
        pending_fork_session_id=row["pending_fork_session_id"] or "",
        pending_fork_resume_at=row["pending_fork_resume_at"] or "",
        pending_resume_at=row["pending_resume_at"] or "",
        archived=bool(row["archived"]),
        parent_session_id=row["parent_session_id"] or "",
        aside_anchor_session_id=row["aside_anchor_session_id"] or "",
        aside_anchor_message_id=row["aside_anchor_message_id"] or "",
        aside_quote=row["aside_quote"] or "",
    )


def _parse_metadata_json(raw: Optional[str]) -> Dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _row_to_chat_message(row: sqlite3.Row) -> ChatMessage:
    return ChatMessage(
        id=row["id"],
        session_id=row["session_id"],
        seq=int(row["seq"]),
        role=row["role"],
        kind=row["kind"],
        content=row["content"],
        metadata=_parse_metadata_json(row["metadata_json"]),
        status=row["status"],
        created_at=row["created_at"],
    )


def _row_to_attachment(row: sqlite3.Row) -> Attachment:
    return Attachment(
        id=row["id"],
        session_id=row["session_id"],
        filename=row["filename"],
        media_type=row["media_type"],
        size=int(row["size"]),
        disk_path=row["disk_path"],
        created_at=row["created_at"],
    )


def _harden_db_permissions(resolved: Path) -> None:
    parent = resolved.parent
    protected_parents = {
        Path("/"),
        Path.home().resolve(),
        Path(tempfile.gettempdir()).resolve(),
    }
    if parent not in protected_parents:
        try:
            os.chmod(parent, 0o700)
        except OSError:
            pass
    for candidate in (resolved, Path(f"{resolved}-wal"), Path(f"{resolved}-shm")):
        if candidate.exists():
            try:
                os.chmod(candidate, 0o600)
            except OSError:
                pass


class Store:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        resolved_file: Optional[Path] = None
        if db_path != ":memory:":
            resolved_file = Path(db_path).expanduser().resolve()
            resolved_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not resolved_file.exists():
                fd = os.open(str(resolved_file), os.O_CREAT | os.O_RDWR, 0o600)
                os.close(fd)
            resolved_path = str(resolved_file)
        else:
            resolved_path = db_path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(resolved_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(SCHEMA_SQL)
            self._migrate_schema()
            self._conn.commit()
        if resolved_file is not None:
            _harden_db_permissions(resolved_file)

    def _migrate_schema(self) -> None:
        rows = self._conn.execute("PRAGMA table_info(sessions)").fetchall()
        existing_cols = {row["name"] for row in rows}
        for col_name, col_def in _SESSION_V2_COLUMNS:
            if col_name not in existing_cols:
                self._conn.execute(f"ALTER TABLE sessions ADD COLUMN {col_name} {col_def}")
        self._conn.execute(
            "UPDATE sessions SET updated_at = created_at WHERE updated_at = '' OR updated_at IS NULL"
        )
        self._conn.execute(
            "UPDATE sessions SET permission_mode = 'read_only' WHERE permission_mode = 'plan'"
        )
        self._conn.execute(
            "UPDATE sessions SET permission_mode = 'full' "
            "WHERE permission_mode IS NULL OR permission_mode NOT IN ('full', 'read_only')"
        )
        self._conn.execute("DROP TABLE IF EXISTS diff_notes")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_aside_anchor ON sessions(aside_anchor_session_id)"
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _fetch_one(
        self,
        sql: str,
        params: Tuple[Any, ...],
        mapper: Callable[[sqlite3.Row], _T],
    ) -> Optional[_T]:
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
            return mapper(row) if row is not None else None

    def _fetch_all(
        self,
        sql: str,
        params: Tuple[Any, ...],
        mapper: Callable[[sqlite3.Row], _T],
    ) -> List[_T]:
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [mapper(r) for r in rows]

    def _delete_by_id(self, table: str, record_id: str) -> bool:
        with self._lock:
            with self._conn:
                cur = self._conn.execute(f"DELETE FROM {table} WHERE id = ?", (record_id,))
            return cur.rowcount > 0

    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM app_settings WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row is not None else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
                    (key, str(value)),
                )

    def upsert_repo(self, name: str, path: str, default_branch: str) -> Repo:
        with self._lock:
            with self._conn:
                existing = self._conn.execute(
                    "SELECT * FROM repos WHERE path = ?", (path,)
                ).fetchone()
                if existing is not None:
                    self._conn.execute(
                        "UPDATE repos SET name = ?, default_branch = ? WHERE id = ?",
                        (name, default_branch, existing["id"]),
                    )
                    row = self._conn.execute(
                        "SELECT * FROM repos WHERE id = ?", (existing["id"],)
                    ).fetchone()
                    return _row_to_repo(row)
                repo = Repo(
                    id=_new_id(),
                    name=name,
                    path=path,
                    default_branch=default_branch,
                    created_at=utc_now_iso(),
                )
                self._conn.execute(
                    "INSERT INTO repos (id, name, path, default_branch, created_at) VALUES (?, ?, ?, ?, ?)",
                    (repo.id, repo.name, repo.path, repo.default_branch, repo.created_at),
                )
                return repo

    def list_repos(self) -> List[Repo]:
        return self._fetch_all("SELECT * FROM repos ORDER BY created_at ASC", (), _row_to_repo)

    def get_repo(self, repo_id: str) -> Optional[Repo]:
        return self._fetch_one("SELECT * FROM repos WHERE id = ?", (repo_id,), _row_to_repo)

    def delete_repo(self, repo_id: str) -> bool:
        return self._delete_by_id("repos", repo_id)

    def sync_worktrees(self, repo_id: str, live_worktrees: List[Dict[str, Any]]) -> List[Worktree]:
        with self._lock:
            with self._conn:
                existing_rows = self._conn.execute(
                    "SELECT * FROM worktrees WHERE repo_id = ?", (repo_id,)
                ).fetchall()
                existing_by_path = {row["path"]: row for row in existing_rows}
                live_paths = set()
                for item in live_worktrees:
                    wt_path = item["path"]
                    live_paths.add(wt_path)
                    is_main_int = 1 if item.get("is_main") else 0
                    if wt_path in existing_by_path:
                        wt_id = existing_by_path[wt_path]["id"]
                        self._conn.execute(
                            "UPDATE worktrees SET branch = ?, is_main = ? WHERE id = ?",
                            (item["branch"], is_main_int, wt_id),
                        )
                    else:
                        self._conn.execute(
                            "INSERT INTO worktrees (id, repo_id, name, path, branch, is_main, created_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (
                                _new_id(),
                                repo_id,
                                item["name"],
                                wt_path,
                                item["branch"],
                                is_main_int,
                                utc_now_iso(),
                            ),
                        )
                for wt_path, row in existing_by_path.items():
                    if wt_path not in live_paths:
                        self._conn.execute("DELETE FROM worktrees WHERE id = ?", (row["id"],))
            return self.list_worktrees(repo_id)

    def create_worktree_record(
        self, repo_id: str, name: str, path: str, branch: str, is_main: bool = False
    ) -> Worktree:
        with self._lock:
            with self._conn:
                existing = self._conn.execute(
                    "SELECT * FROM worktrees WHERE path = ?", (path,)
                ).fetchone()
                if existing is not None:
                    self._conn.execute(
                        "UPDATE worktrees SET name = ?, branch = ?, is_main = ? WHERE id = ?",
                        (name, branch, 1 if is_main else 0, existing["id"]),
                    )
                    row = self._conn.execute(
                        "SELECT * FROM worktrees WHERE id = ?", (existing["id"],)
                    ).fetchone()
                    return _row_to_worktree(row)
                wt = Worktree(
                    id=_new_id(),
                    repo_id=repo_id,
                    name=name,
                    path=path,
                    branch=branch,
                    is_main=is_main,
                    created_at=utc_now_iso(),
                )
                self._conn.execute(
                    "INSERT INTO worktrees (id, repo_id, name, path, branch, is_main, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (wt.id, wt.repo_id, wt.name, wt.path, wt.branch, 1 if wt.is_main else 0, wt.created_at),
                )
                return wt

    def list_worktrees(self, repo_id: Optional[str] = None) -> List[Worktree]:
        if repo_id is None:
            return self._fetch_all(
                "SELECT * FROM worktrees ORDER BY is_main DESC, created_at ASC",
                (),
                _row_to_worktree,
            )
        return self._fetch_all(
            "SELECT * FROM worktrees WHERE repo_id = ? ORDER BY is_main DESC, created_at ASC",
            (repo_id,),
            _row_to_worktree,
        )

    def get_worktree(self, wt_id: str) -> Optional[Worktree]:
        return self._fetch_one("SELECT * FROM worktrees WHERE id = ?", (wt_id,), _row_to_worktree)

    def delete_worktree(self, wt_id: str) -> bool:
        return self._delete_by_id("worktrees", wt_id)

    def create_session(self, record: SessionRecord) -> SessionRecord:
        updated_at = record.updated_at or record.created_at
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "INSERT INTO sessions ("
                    "id, worktree_id, title, agent_type, command, cwd, tmux_session, "
                    "env_overrides_json, created_at, mode, provider_session_id, model, "
                    "reasoning_effort, permission_mode, title_source, updated_at, resolved_model, "
                    "fork_parent_session_id, pending_fork_session_id, pending_fork_resume_at, "
                    "pending_resume_at, archived, parent_session_id, "
                    "aside_anchor_session_id, aside_anchor_message_id, aside_quote"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.id,
                        record.worktree_id,
                        record.title,
                        record.agent_type,
                        record.command,
                        record.cwd,
                        record.tmux_session,
                        record.env_overrides_json,
                        record.created_at,
                        record.mode,
                        record.provider_session_id,
                        record.model,
                        record.reasoning_effort,
                        record.permission_mode,
                        record.title_source,
                        updated_at,
                        record.resolved_model,
                        record.fork_parent_session_id,
                        record.pending_fork_session_id,
                        record.pending_fork_resume_at,
                        record.pending_resume_at,
                        1 if record.archived else 0,
                        record.parent_session_id,
                        record.aside_anchor_session_id,
                        record.aside_anchor_message_id,
                        record.aside_quote,
                    ),
                )
            return record

    def update_session(self, session_id: str, **fields: Any) -> Optional[SessionRecord]:
        updates: Dict[str, Any] = {}
        for key, value in fields.items():
            if key not in _UPDATABLE_SESSION_FIELDS:
                raise ValueError(f"Unsupported session field: {key}")
            if key == "archived":
                updates[key] = 1 if value else 0
            else:
                updates[key] = value
        if not updates:
            return self.get_session(session_id)
        if "updated_at" not in updates and set(updates.keys()) != {"archived"}:
            updates["updated_at"] = utc_now_iso()
        set_clause = ", ".join(f"{col} = ?" for col in updates)
        params = list(updates.values()) + [session_id]
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    f"UPDATE sessions SET {set_clause} WHERE id = ?",
                    params,
                )
                if cur.rowcount == 0:
                    return None
                row = self._conn.execute(
                    "SELECT * FROM sessions WHERE id = ?", (session_id,)
                ).fetchone()
            return _row_to_session(row) if row is not None else None

    def list_sessions(self, worktree_id: Optional[str] = None) -> List[SessionRecord]:
        if worktree_id is None:
            return self._fetch_all(
                "SELECT * FROM sessions WHERE aside_anchor_session_id = '' ORDER BY created_at ASC",
                (),
                _row_to_session,
            )
        return self._fetch_all(
            "SELECT * FROM sessions WHERE worktree_id = ? AND aside_anchor_session_id = '' ORDER BY created_at ASC",
            (worktree_id,),
            _row_to_session,
        )

    def list_asides(self, anchor_session_id: str) -> List[SessionRecord]:
        return self._fetch_all(
            "SELECT * FROM sessions WHERE aside_anchor_session_id = ? ORDER BY created_at ASC",
            (anchor_session_id,),
            _row_to_session,
        )

    def get_session(self, session_id: str) -> Optional[SessionRecord]:
        return self._fetch_one("SELECT * FROM sessions WHERE id = ?", (session_id,), _row_to_session)

    def delete_session(self, session_id: str) -> bool:
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "DELETE FROM sessions WHERE aside_anchor_session_id = ?",
                    (session_id,),
                )
                cur = self._conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            return cur.rowcount > 0

    def delete_orphaned_asides(self, anchor_session_id: str) -> List[str]:
        with self._lock:
            with self._conn:
                rows = self._conn.execute(
                    "SELECT id FROM sessions "
                    "WHERE aside_anchor_session_id = ? "
                    "AND aside_anchor_message_id NOT IN ("
                    "SELECT id FROM chat_messages WHERE session_id = ?"
                    ")",
                    (anchor_session_id, anchor_session_id),
                ).fetchall()
                orphan_ids = [str(row["id"]) for row in rows]
                if orphan_ids:
                    placeholders = ",".join("?" for _ in orphan_ids)
                    self._conn.execute(
                        f"DELETE FROM sessions WHERE id IN ({placeholders})",
                        orphan_ids,
                    )
            return orphan_ids

    def list_chat_messages(self, session_id: str) -> List[ChatMessage]:
        return self._fetch_all(
            "SELECT * FROM chat_messages WHERE session_id = ? ORDER BY seq ASC, created_at ASC",
            (session_id,),
            _row_to_chat_message,
        )

    def get_chat_message(self, msg_id: str) -> Optional[ChatMessage]:
        return self._fetch_one("SELECT * FROM chat_messages WHERE id = ?", (msg_id,), _row_to_chat_message)

    def get_last_chat_message(self, session_id: str) -> Optional[ChatMessage]:
        return self._fetch_one(
            "SELECT * FROM chat_messages WHERE session_id = ? ORDER BY seq DESC, created_at DESC LIMIT 1",
            (session_id,),
            _row_to_chat_message,
        )

    def append_chat_message(
        self,
        session_id: str,
        role: str,
        kind: str,
        content: str,
        metadata: Optional[Dict[str, Any]] = None,
        status: str = "done",
        msg_id: Optional[str] = None,
        created_at: Optional[str] = None,
    ) -> ChatMessage:
        message_id = msg_id or _new_id()
        now = created_at or utc_now_iso()
        meta_dict = dict(metadata) if metadata else {}
        meta_json = json.dumps(meta_dict, separators=(",", ":"))
        with self._lock:
            with self._conn:
                row = self._conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM chat_messages WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                next_seq = int(row["max_seq"]) + 1 if row is not None else 1
                self._conn.execute(
                    "INSERT INTO chat_messages "
                    "(id, session_id, seq, role, kind, content, metadata_json, status, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        message_id,
                        session_id,
                        next_seq,
                        role,
                        kind,
                        content,
                        meta_json,
                        status,
                        now,
                    ),
                )
                self._conn.execute(
                    "UPDATE sessions SET updated_at = ? WHERE id = ?",
                    (now, session_id),
                )
        return ChatMessage(
            id=message_id,
            session_id=session_id,
            seq=next_seq,
            role=role,
            kind=kind,
            content=content,
            metadata=meta_dict,
            status=status,
            created_at=now,
        )

    def update_chat_message(
        self,
        msg_id: str,
        content: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        status: Optional[str] = None,
    ) -> Optional[ChatMessage]:
        clauses: List[str] = []
        params: List[Any] = []
        if content is not None:
            clauses.append("content = ?")
            params.append(content)
        if metadata is not None:
            clauses.append("metadata_json = ?")
            params.append(json.dumps(metadata, separators=(",", ":")))
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if not clauses:
            return self.get_chat_message(msg_id)
        params.append(msg_id)
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    f"UPDATE chat_messages SET {', '.join(clauses)} WHERE id = ?",
                    params,
                )
                if cur.rowcount == 0:
                    return None
                row = self._conn.execute(
                    "SELECT * FROM chat_messages WHERE id = ?", (msg_id,)
                ).fetchone()
            return _row_to_chat_message(row) if row is not None else None

    def delete_chat_message(self, msg_id: str) -> bool:
        return self._delete_by_id("chat_messages", msg_id)

    def delete_chat_messages_from_seq(self, session_id: str, min_seq: int) -> int:
        now = utc_now_iso()
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "DELETE FROM chat_messages WHERE session_id = ? AND seq >= ?",
                    (session_id, int(min_seq)),
                )
                self._conn.execute(
                    "UPDATE sessions SET updated_at = ? WHERE id = ?",
                    (now, session_id),
                )
            return cur.rowcount

    def create_attachment(self, attachment: Attachment) -> Attachment:
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "INSERT INTO attachments "
                    "(id, session_id, filename, media_type, size, disk_path, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        attachment.id,
                        attachment.session_id,
                        attachment.filename,
                        attachment.media_type,
                        attachment.size,
                        attachment.disk_path,
                        attachment.created_at,
                    ),
                )
        return attachment

    def get_attachment(self, attachment_id: str) -> Optional[Attachment]:
        return self._fetch_one(
            "SELECT * FROM attachments WHERE id = ?", (attachment_id,), _row_to_attachment
        )

    def list_attachments_for_session(self, session_id: str) -> List[Attachment]:
        return self._fetch_all(
            "SELECT * FROM attachments WHERE session_id = ? ORDER BY created_at ASC",
            (session_id,),
            _row_to_attachment,
        )

    def delete_attachment(self, attachment_id: str) -> bool:
        return self._delete_by_id("attachments", attachment_id)
