from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
import json
from typing import Any, Dict, Optional


_SENSITIVE_ENV_MARKERS = (
    "TOKEN",
    "KEY",
    "SECRET",
    "PASSWORD",
    "AUTH",
    "COOKIE",
    "CREDENTIAL",
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_sensitive_env_key(key: str) -> bool:
    upper = key.upper()
    return any(marker in upper for marker in _SENSITIVE_ENV_MARKERS)


def redact_env_overrides(env: Dict[str, str]) -> Dict[str, str]:
    return {
        k: ("***redacted***" if is_sensitive_env_key(k) else v)
        for k, v in env.items()
    }


class SessionStatus(str, Enum):
    RUNNING = "running"
    NEEDS_INPUT = "needs_input"
    IDLE = "idle"
    EXITED = "exited"


class SessionMode(str, Enum):
    CHAT = "chat"
    TERMINAL = "terminal"


class PermissionMode(str, Enum):
    DEFAULT = "default"
    ACCEPT_EDITS = "acceptEdits"
    PLAN = "plan"
    FULL = "full"


class NoteStatus(str, Enum):
    OPEN = "open"
    SENT = "sent"


class AgentType(str, Enum):
    CLAUDE = "claude"
    CODEX = "codex"
    OPENCODE = "opencode"
    SHELL = "shell"
    CUSTOM = "custom"


class OrcaError(Exception):
    status_code: int = 400

    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class ValidationError(OrcaError):
    status_code = 400


class NotFoundError(OrcaError):
    status_code = 404


class ConflictError(OrcaError):
    status_code = 409


class GitCommandError(OrcaError):
    status_code = 400


@dataclass(frozen=True)
class Repo:
    id: str
    name: str
    path: str
    default_branch: str
    created_at: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Worktree:
    id: str
    repo_id: str
    name: str
    path: str
    branch: str
    is_main: bool
    created_at: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SessionRecord:
    id: str
    worktree_id: str
    title: str
    agent_type: str
    command: str
    cwd: str
    tmux_session: Optional[str]
    env_overrides_json: str
    created_at: str
    mode: str = SessionMode.TERMINAL.value
    provider_session_id: str = ""
    model: str = ""
    permission_mode: str = PermissionMode.DEFAULT.value
    title_source: str = "default"
    updated_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["env_overrides_json"] = json.dumps(redact_env_overrides(self.env_overrides()))
        if not data["updated_at"]:
            data["updated_at"] = self.created_at
        return data

    def env_overrides(self) -> Dict[str, str]:
        try:
            parsed = json.loads(self.env_overrides_json)
        except ValueError:
            return {}
        if not isinstance(parsed, dict):
            return {}
        return {str(k): str(v) for k, v in parsed.items()}


@dataclass(frozen=True)
class ChatMessage:
    id: str
    session_id: str
    seq: int
    role: str
    kind: str
    content: str
    metadata: Dict[str, Any] = field(default_factory=dict)
    status: str = "done"
    created_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PendingApproval:
    request_id: str
    session_id: str
    tool_name: str
    title: str
    summary: str
    input: Dict[str, Any]
    status: str
    created_at: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DiffNote:
    id: str
    worktree_id: str
    file_path: str
    line_number: int
    side: str
    body: str
    status: str
    created_at: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DetectedAgent:
    id: str
    label: str
    command: str
    available: bool
    path: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
