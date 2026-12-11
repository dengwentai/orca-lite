from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
import json
import os
from pathlib import Path
import re
import shutil
from typing import Any, Dict, List, Optional
import uuid


_SENSITIVE_ENV_MARKERS = (
    "TOKEN",
    "KEY",
    "SECRET",
    "PASSWORD",
    "AUTH",
    "COOKIE",
    "CREDENTIAL",
)
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
VALID_EFFORT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}\Z")
MAX_ATTACHMENTS_PER_MESSAGE = 6


def new_id() -> str:
    return uuid.uuid4().hex[:12]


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


def _candidate_binary_paths(name: str) -> List[Path]:
    home = Path.home()
    candidates: List[Path] = [
        home / ".local" / "bin" / name,
        home / ".claude" / "local" / name,
        home / ".npm-global" / "bin" / name,
        Path("/opt/homebrew/bin") / name,
        Path("/usr/local/bin") / name,
    ]
    orca_runtime_dir = home / "Library" / "Application Support" / "orca" / "agent-runtimes" / name
    if orca_runtime_dir.is_dir():
        try:
            versions = sorted(orca_runtime_dir.iterdir(), key=lambda p: p.name, reverse=True)
        except OSError:
            versions = []
        for ver_dir in versions:
            candidates.append(ver_dir / "bin" / name)
    return candidates


def resolve_binary(name: str) -> Optional[str]:
    direct = shutil.which(name)
    if direct:
        return direct
    if os.sep in name or (os.altsep and os.altsep in name):
        return None
    for candidate in _candidate_binary_paths(name):
        if candidate.is_file() and os.access(str(candidate), os.X_OK):
            return str(candidate)
    return None


class SessionStatus(str, Enum):
    RUNNING = "running"
    NEEDS_INPUT = "needs_input"
    IDLE = "idle"
    EXITED = "exited"


class SessionMode(str, Enum):
    CHAT = "chat"
    TERMINAL = "terminal"


class PermissionMode(str, Enum):
    FULL = "full"
    READ_ONLY = "read_only"


ORCA_CTL_ENV_KEYS = (
    "ORCA_LITE_URL",
    "ORCA_LITE_SESSION_ID",
    "ORCA_LITE_WORKTREE_ID",
    "ORCA_LITE_PARENT_SESSION_ID",
    "ORCA_LITE_TOKEN",
)


class AgentType(str, Enum):
    CLAUDE = "claude"
    CODEX = "codex"
    SHELL = "shell"
    CUSTOM = "custom"


CHAT_AGENT_TYPES = frozenset({AgentType.CLAUDE.value, AgentType.CODEX.value})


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


def normalize_permission_mode(raw: Any, default: str = PermissionMode.FULL.value) -> str:
    if raw is None:
        return default
    if raw == PermissionMode.FULL.value:
        return PermissionMode.FULL.value
    if raw in (PermissionMode.READ_ONLY.value, "plan"):
        return PermissionMode.READ_ONLY.value
    raise ValidationError("Invalid permission_mode")


def validate_env_overrides(env_overrides: Optional[Dict[str, str]]) -> Dict[str, str]:
    clean: Dict[str, str] = {}
    if not env_overrides:
        return clean
    for key, val in env_overrides.items():
        key_str = str(key)
        if not ENV_KEY_RE.match(key_str):
            raise ValidationError(f"Invalid environment variable name: {key_str}")
        clean[key_str] = str(val)
    return clean


def validate_reasoning_effort(raw: str) -> str:
    if not isinstance(raw, str) or "\x00" in raw or "\r" in raw or "\n" in raw:
        raise ValidationError("Invalid reasoning_effort")
    clean = raw.strip()
    if clean and not VALID_EFFORT_RE.match(clean):
        raise ValidationError("Invalid reasoning_effort")
    return clean


def validate_model(raw: str) -> str:
    if not isinstance(raw, str) or "\x00" in raw or "\r" in raw or "\n" in raw:
        raise ValidationError("Invalid model")
    clean = raw.strip()
    if clean.startswith("-"):
        raise ValidationError("Invalid model")
    return clean


def validate_provider_session_id(raw: str) -> str:
    if not isinstance(raw, str) or "\x00" in raw or "\r" in raw or "\n" in raw:
        raise ValidationError("Invalid provider_session_id")
    clean = raw.strip()
    if clean.startswith("-"):
        raise ValidationError("Invalid provider_session_id")
    return clean


def validate_attachment_ids(raw_ids: Any) -> List[str]:
    if raw_ids is None:
        return []
    if not isinstance(raw_ids, list):
        raise ValidationError("attachment_ids must be a list")
    if len(raw_ids) > MAX_ATTACHMENTS_PER_MESSAGE:
        raise ValidationError(f"At most {MAX_ATTACHMENTS_PER_MESSAGE} attachments are allowed per message")
    result: List[str] = []
    for item in raw_ids:
        if not isinstance(item, str) or not item.strip():
            raise ValidationError("attachment_ids must contain non-empty strings")
        result.append(item.strip())
    return result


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
    reasoning_effort: str = ""
    permission_mode: str = PermissionMode.FULL.value
    title_source: str = "default"
    updated_at: str = ""
    resolved_model: str = ""
    fork_parent_session_id: str = ""
    pending_fork_session_id: str = ""
    pending_fork_resume_at: str = ""
    pending_resume_at: str = ""
    archived: bool = False
    parent_session_id: str = ""
    aside_anchor_session_id: str = ""
    aside_anchor_message_id: str = ""
    aside_quote: str = ""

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
    kind: str = "approval"
    questions: List[Dict[str, Any]] = field(default_factory=list)
    plan_text: str = ""
    allow_session_supported: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Attachment:
    id: str
    session_id: str
    filename: str
    media_type: str
    size: int
    disk_path: str
    created_at: str

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "filename": self.filename,
            "media_type": self.media_type,
            "size": self.size,
            "url": f"/api/attachments/{self.id}",
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class DetectedAgent:
    id: str
    label: str
    command: str
    available: bool
    path: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
