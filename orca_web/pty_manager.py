from __future__ import annotations

import base64
import fcntl
import json
import os
import pty
import re
import select
import shlex
import shutil
import signal
import struct
import subprocess
import termios
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .models import (
    AgentType,
    DetectedAgent,
    NotFoundError,
    SessionRecord,
    SessionStatus,
    ValidationError,
    new_id,
    redact_env_overrides,
    resolve_binary,
    utc_now_iso,
    validate_env_overrides,
)
from .websocket import WebSocketConnection

SCROLLBACK_LIMIT = 131072
_ORCA_CTL_ENV_KEYS = (
    "ORCA_WEB_URL",
    "ORCA_WEB_TOKEN",
    "ORCA_WEB_SESSION_ID",
    "ORCA_WEB_WORKTREE_ID",
)
DEFAULT_IDLE_THRESHOLD = 2.5
_RECENT_TAIL_LIMIT = 1024
BRACKETED_PASTE_START = "\x1b[200~"
BRACKETED_PASTE_END = "\x1b[201~"

_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])"
)
_PROMPT_CUE_RE = re.compile(
    r"(?:"
    r"\?\s*$"
    r"|\(\s*[yY]\s*/\s*[nN]\s*\)"
    r"|\[\s*[yY]\s*/\s*[nN]\s*\]"
    r"|\(\s*yes\s*/\s*no\s*\)"
    r"|\b(?:Allow|Approve|Continue|Confirm|Proceed)\b"
    r"|(?i:\b(?:password|passphrase)\s*:\s*$)"
    r")"
)

StatusCallback = Callable[[str, str, SessionStatus, Optional[int]], None]
ControlEnvProvider = Callable[[str, str], Dict[str, str]]


def detect_agents() -> List[DetectedAgent]:
    shell_cmd = os.environ.get("SHELL") or "/bin/bash"
    if not shutil.which(shell_cmd) and not os.path.exists(shell_cmd):
        shell_cmd = "/bin/sh"
    specs = [
        (AgentType.CLAUDE.value, "Claude Code", "claude"),
        (AgentType.CODEX.value, "Codex CLI", "codex"),
        (AgentType.SHELL.value, "Shell", shell_cmd),
    ]
    agents: List[DetectedAgent] = []
    for agent_id, label, command in specs:
        found = resolve_binary(command)
        agents.append(
            DetectedAgent(
                id=agent_id,
                label=label,
                command=command,
                available=found is not None,
                path=found,
            )
        )
    return agents


_CHAT_ONLY_AGENT_TYPES = frozenset({AgentType.CLAUDE.value, AgentType.CODEX.value})
_TERMINAL_AGENT_TYPES = frozenset({AgentType.SHELL.value, AgentType.CUSTOM.value})


def resolve_command(agent_type: str, command_override: Optional[str] = None) -> List[str]:
    if agent_type in _CHAT_ONLY_AGENT_TYPES:
        raise ValidationError("Use Chat mode for claude/codex")
    if agent_type not in _TERMINAL_AGENT_TYPES:
        raise ValidationError(f"Unsupported terminal agent_type: {agent_type}")
    if command_override is not None and command_override.strip():
        try:
            argv = shlex.split(command_override.strip())
        except ValueError as exc:
            raise ValidationError(f"Invalid command syntax: {exc}") from exc
        if not argv:
            raise ValidationError("Command cannot be empty")
    elif agent_type == AgentType.SHELL.value:
        shell_cmd = os.environ.get("SHELL") or "/bin/bash"
        if not shutil.which(shell_cmd):
            shell_cmd = "/bin/sh"
        argv = [shell_cmd]
    else:
        raise ValidationError("Custom agent_type requires a command")

    resolved = resolve_binary(argv[0])
    if resolved is None:
        raise ValidationError(f"Executable not found on PATH: {argv[0]}")
    argv[0] = resolved
    return argv


def _looks_like_needs_input(raw_tail: bytes) -> bool:
    if not raw_tail:
        return False
    decoded = raw_tail.decode("utf-8", errors="replace")
    cleaned = _ANSI_ESCAPE_RE.sub("", decoded).replace("\r", "")
    if not cleaned.strip():
        return False
    last_lines = [line for line in cleaned.splitlines() if line.strip()][-3:]
    if not last_lines:
        return False
    return _PROMPT_CUE_RE.search("\n".join(last_lines)) is not None


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    packed = struct.pack("HHHH", rows, cols, 0, 0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, packed)


def _setup_controlling_tty() -> None:
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def _kill_tmux_session(tmux_name: Optional[str], tmux_available: bool) -> bool:
    if not tmux_name or not tmux_available:
        return False
    proc = subprocess.run(
        ["tmux", "kill-session", "-t", tmux_name],
        capture_output=True,
        check=False,
    )
    return proc.returncode == 0


def _spawn_pty_process(
    argv: List[str],
    cwd: Optional[str],
    env: Dict[str, str],
    cols: int,
    rows: int,
) -> Tuple[int, subprocess.Popen]:
    clamped_cols = _clamp(int(cols), 10, 500)
    clamped_rows = _clamp(int(rows), 4, 200)
    master_fd, slave_fd = pty.openpty()
    try:
        _set_winsize(slave_fd, clamped_rows, clamped_cols)
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            preexec_fn=_setup_controlling_tty,
        )
    except Exception:
        os.close(master_fd)
        os.close(slave_fd)
        raise
    os.close(slave_fd)
    return master_fd, proc


def _trim_utf8_buffer(buf: bytearray, limit: int) -> None:
    if len(buf) <= limit:
        return
    cut = len(buf) - limit
    while cut < len(buf) and (buf[cut] & 0xC0) == 0x80:
        cut += 1
    del buf[:cut]


def format_pty_input(text: str, submit: bool = False) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if submit:
        body = normalized.rstrip("\n")
        if "\n" in body:
            return f"{BRACKETED_PASTE_START}{body}{BRACKETED_PASTE_END}\r"
        return f"{body}\r"
    if "\n" in normalized:
        return f"{BRACKETED_PASTE_START}{normalized}{BRACKETED_PASTE_END}"
    return normalized


class PtySession:
    def __init__(
        self,
        record: SessionRecord,
        master_fd: int,
        proc: subprocess.Popen,
        on_status_change: Optional[StatusCallback],
    ) -> None:
        self.record = record
        self.master_fd: Optional[int] = master_fd
        self.proc = proc
        self.pid = proc.pid
        self.tmux_session_name = record.tmux_session
        self.scrollback = bytearray()
        self.subscribers: Set[WebSocketConnection] = set()
        self.status = SessionStatus.IDLE
        self.last_output_at = time.monotonic()
        self.last_input_at = self.last_output_at
        self.exit_code: Optional[int] = None
        self._recent_tail = bytearray()
        self._lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._broadcast_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._on_status_change = on_status_change
        self._reader_thread = threading.Thread(
            target=self._read_loop,
            name=f"orca-pty-{record.id}",
            daemon=True,
        )
        self._reader_thread.start()

    def summary(self) -> Dict[str, Any]:
        with self._lock:
            data = self.record.to_dict()
            data["status"] = self.status.value
            data["exit_code"] = self.exit_code
            data["pid"] = self.pid
            data["last_output_at"] = self.last_output_at
            return data

    def subscribe(self, ws: WebSocketConnection) -> None:
        with self._broadcast_lock:
            with self._lock:
                replay = bytes(self.scrollback)
                status = self.status
                exit_code = self.exit_code
                is_live = status != SessionStatus.EXITED
                if is_live:
                    self.subscribers.add(ws)
            ok = True
            if replay:
                ok = ws.send_json(
                    {
                        "type": "output",
                        "data": base64.b64encode(replay).decode("ascii"),
                    }
                )
            if ok:
                ok = ws.send_json(
                    {
                        "type": "status",
                        "status": status.value,
                        "exit_code": exit_code,
                    }
                )
            if not ok and is_live:
                with self._lock:
                    self.subscribers.discard(ws)

    def unsubscribe(self, ws: WebSocketConnection) -> None:
        with self._lock:
            self.subscribers.discard(ws)

    def _send_to_targets(self, targets: List[WebSocketConnection], message: Dict[str, Any]) -> None:
        dead: Set[WebSocketConnection] = set()
        for ws in targets:
            if not ws.send_json(message):
                dead.add(ws)
        if dead:
            with self._lock:
                self.subscribers.difference_update(dead)

    def _close_subscribers(self, code: int = 1000) -> None:
        with self._lock:
            targets = list(self.subscribers)
            self.subscribers.clear()
        for ws in targets:
            ws.close(code)

    def _handle_output(self, chunk: bytes) -> None:
        status_changed = False
        with self._broadcast_lock:
            with self._lock:
                self.scrollback.extend(chunk)
                _trim_utf8_buffer(self.scrollback, SCROLLBACK_LIMIT)
                self._recent_tail.extend(chunk)
                _trim_utf8_buffer(self._recent_tail, _RECENT_TAIL_LIMIT)
                self.last_output_at = time.monotonic()
                if self.status not in (SessionStatus.RUNNING, SessionStatus.EXITED):
                    self.status = SessionStatus.RUNNING
                    status_changed = True
                exit_code = self.exit_code
                targets = list(self.subscribers)

            self._send_to_targets(
                targets,
                {"type": "output", "data": base64.b64encode(chunk).decode("ascii")},
            )
            if status_changed:
                self._send_to_targets(
                    targets,
                    {"type": "status", "status": SessionStatus.RUNNING.value, "exit_code": exit_code},
                )

        if status_changed and self._on_status_change is not None:
            self._on_status_change(self.record.id, self.record.worktree_id, SessionStatus.RUNNING, exit_code)

    def check_idle(self, now: float, threshold: float) -> None:
        new_status: Optional[SessionStatus] = None
        exit_code: Optional[int] = None
        with self._broadcast_lock:
            with self._lock:
                if self.status != SessionStatus.RUNNING:
                    return
                if now - self.last_output_at < threshold:
                    return
                is_shell = self.record.agent_type == AgentType.SHELL.value
                new_status = (
                    SessionStatus.IDLE
                    if is_shell
                    else (
                        SessionStatus.NEEDS_INPUT
                        if _looks_like_needs_input(bytes(self._recent_tail))
                        else SessionStatus.IDLE
                    )
                )
                self.status = new_status
                exit_code = self.exit_code
                targets = list(self.subscribers)
            self._send_to_targets(
                targets,
                {"type": "status", "status": new_status.value, "exit_code": exit_code},
            )
        if new_status is not None and self._on_status_change is not None:
            self._on_status_change(self.record.id, self.record.worktree_id, new_status, exit_code)

    def _close_master_fd(self) -> None:
        with self._io_lock:
            with self._lock:
                fd = self.master_fd
                self.master_fd = None
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _signal_process_group(self, sig: int) -> None:
        try:
            os.killpg(os.getpgid(self.pid), sig)
        except OSError:
            try:
                if sig == signal.SIGKILL:
                    self.proc.kill()
                else:
                    self.proc.terminate()
            except OSError:
                pass

    def _reap_process(self) -> Optional[int]:
        try:
            return self.proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            pass
        self._signal_process_group(signal.SIGTERM)
        try:
            return self.proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            pass
        self._signal_process_group(signal.SIGKILL)
        try:
            return self.proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            return self.proc.poll()

    def _mark_exited(self, exit_code: Optional[int], close_code: int = 1000) -> None:
        emit = False
        with self._broadcast_lock:
            with self._lock:
                if self.status != SessionStatus.EXITED:
                    self.status = SessionStatus.EXITED
                    self.exit_code = exit_code
                    emit = True
                targets = list(self.subscribers)
            if emit:
                self._send_to_targets(
                    targets,
                    {"type": "status", "status": SessionStatus.EXITED.value, "exit_code": exit_code},
                )
        if emit and self._on_status_change is not None:
            self._on_status_change(self.record.id, self.record.worktree_id, SessionStatus.EXITED, exit_code)
        self._close_subscribers(close_code)

    def _read_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                fd = self.master_fd
            if fd is None:
                break
            try:
                ready, _, _ = select.select([fd], [], [], 0.2)
            except (OSError, ValueError):
                break
            if not ready:
                if self.proc.poll() is not None:
                    try:
                        chunk = os.read(fd, 4096)
                        if chunk:
                            self._handle_output(chunk)
                            continue
                    except OSError:
                        pass
                    break
                continue
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            self._handle_output(chunk)

        exit_code = self._reap_process()
        self._close_master_fd()
        self._mark_exited(exit_code, close_code=1000)

    def write_input(self, text: str) -> None:
        data = text.encode("utf-8")
        with self._io_lock:
            with self._lock:
                if self.status == SessionStatus.EXITED or self.master_fd is None:
                    raise ValidationError("Session is not running")
                fd = self.master_fd
                self.last_input_at = time.monotonic()

            view = memoryview(data)
            written = 0
            while written < len(view):
                try:
                    count = os.write(fd, view[written:])
                except OSError as exc:
                    raise ValidationError(f"Failed writing to PTY: {exc}") from exc
                if count <= 0:
                    break
                written += count

        if "\r" in text or "\n" in text:
            status_changed = False
            exit_code: Optional[int] = None
            with self._broadcast_lock:
                with self._lock:
                    if self.status == SessionStatus.NEEDS_INPUT:
                        self.status = SessionStatus.RUNNING
                        self.last_output_at = time.monotonic()
                        self._recent_tail.clear()
                        status_changed = True
                        exit_code = self.exit_code
                    targets = list(self.subscribers)
                if status_changed:
                    self._send_to_targets(
                        targets,
                        {"type": "status", "status": SessionStatus.RUNNING.value, "exit_code": exit_code},
                    )
            if status_changed and self._on_status_change is not None:
                self._on_status_change(
                    self.record.id, self.record.worktree_id, SessionStatus.RUNNING, exit_code
                )

    def resize(self, cols: int, rows: int) -> None:
        clamped_cols = _clamp(int(cols), 10, 500)
        clamped_rows = _clamp(int(rows), 4, 200)
        with self._io_lock:
            with self._lock:
                fd = self.master_fd
                alive = self.status != SessionStatus.EXITED
            if fd is None or not alive:
                return
            try:
                _set_winsize(fd, clamped_rows, clamped_cols)
            except OSError:
                return
        self._signal_process_group(signal.SIGWINCH)

    def terminate(self, kill_tmux: bool = True, tmux_available: bool = False) -> None:
        self._stop_event.set()
        if kill_tmux:
            _kill_tmux_session(self.tmux_session_name, tmux_available)
        if self.proc.poll() is None:
            self._signal_process_group(signal.SIGTERM)
            try:
                self.proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                self._signal_process_group(signal.SIGKILL)
                try:
                    self.proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
        if threading.current_thread() is not self._reader_thread:
            self._reader_thread.join(timeout=3.0)
        self._close_master_fd()
        self._mark_exited(self.proc.poll(), close_code=1000 if kill_tmux else 1001)


class PtyManager:
    def __init__(
        self,
        use_tmux: Optional[bool] = None,
        idle_threshold: float = DEFAULT_IDLE_THRESHOLD,
        on_status_change: Optional[StatusCallback] = None,
        control_env_provider: Optional[ControlEnvProvider] = None,
    ) -> None:
        self.tmux_available = shutil.which("tmux") is not None
        self.use_tmux = self.tmux_available if use_tmux is None else (use_tmux and self.tmux_available)
        self._idle_threshold = idle_threshold
        self._on_status_change = on_status_change
        self._control_env_provider = control_env_provider
        self._lock = threading.Lock()
        self._sessions: Dict[str, PtySession] = {}
        self._stop_event = threading.Event()
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop,
            name="orca-pty-monitor",
            daemon=True,
        )
        self._monitor_thread.start()

    def _monitor_loop(self) -> None:
        while not self._stop_event.wait(0.25):
            now = time.monotonic()
            with self._lock:
                sessions = list(self._sessions.values())
            for session in sessions:
                session.check_idle(now, self._idle_threshold)

    def create_session(
        self,
        worktree_id: str,
        cwd: str,
        agent_type: str,
        command_override: Optional[str] = None,
        title: Optional[str] = None,
        cols: int = 120,
        rows: int = 36,
        env_overrides: Optional[Dict[str, str]] = None,
        orca_ctl_enabled: bool = True,
    ) -> PtySession:
        if not os.path.isdir(cwd):
            raise ValidationError(f"Worktree directory does not exist: {cwd}")
        argv = resolve_command(agent_type, command_override)
        clean_env = validate_env_overrides(env_overrides)

        session_id = new_id()
        tmux_name = f"orca-{session_id}" if self.use_tmux else None
        if tmux_name is not None:
            exec_argv = ["tmux", "new-session", "-A", "-s", tmux_name, "-c", cwd, "--", *argv]
        else:
            exec_argv = argv

        child_env = os.environ.copy()
        for ctl_key in _ORCA_CTL_ENV_KEYS:
            child_env.pop(ctl_key, None)
        child_env.setdefault("TERM", "xterm-256color")
        child_env.setdefault("COLORTERM", "truecolor")
        for key, val in clean_env.items():
            if key not in _ORCA_CTL_ENV_KEYS:
                child_env[key] = val
        if orca_ctl_enabled and self._control_env_provider is not None:
            control_env = self._control_env_provider(session_id, worktree_id)
            if control_env:
                ctrl_path = control_env.get("PATH")
                for key, val in control_env.items():
                    if key != "PATH":
                        child_env[key] = val
                if ctrl_path:
                    bin_dir = ctrl_path.split(os.pathsep, 1)[0]
                    cur_path = child_env.get("PATH", "")
                    parts = [p for p in cur_path.split(os.pathsep) if p and p != bin_dir]
                    child_env["PATH"] = f"{bin_dir}{os.pathsep}{os.pathsep.join(parts)}" if parts else bin_dir
        if tmux_name is not None:
            child_env.pop("TMUX", None)
            child_env.pop("TMUX_PANE", None)

        try:
            master_fd, proc = _spawn_pty_process(exec_argv, cwd, child_env, cols, rows)
        except Exception as exc:
            raise ValidationError(f"Failed to start PTY session: {exc}") from exc

        display_title = (title or "").strip() or f"{agent_type}:{os.path.basename(argv[0])}"
        now = utc_now_iso()
        record = SessionRecord(
            id=session_id,
            worktree_id=worktree_id,
            title=display_title,
            agent_type=agent_type,
            command=" ".join(shlex.quote(part) for part in argv),
            cwd=cwd,
            tmux_session=tmux_name,
            env_overrides_json=json.dumps(redact_env_overrides(clean_env)),
            created_at=now,
            updated_at=now,
            orca_ctl_enabled=orca_ctl_enabled,
        )
        live = PtySession(record, master_fd, proc, self._on_status_change)
        with self._lock:
            self._sessions[session_id] = live
        return live

    def has_tmux_session(self, tmux_name: Optional[str]) -> bool:
        if not tmux_name or not self.tmux_available:
            return False
        proc = subprocess.run(
            ["tmux", "has-session", "-t", tmux_name],
            capture_output=True,
            check=False,
        )
        return proc.returncode == 0

    def kill_tmux_session(self, tmux_name: Optional[str]) -> bool:
        return _kill_tmux_session(tmux_name, self.tmux_available)

    def reattach_session(
        self,
        record: SessionRecord,
        cols: int = 120,
        rows: int = 36,
    ) -> Optional[PtySession]:
        existing = self.get(record.id)
        if existing is not None:
            return existing
        if not record.tmux_session or not self.has_tmux_session(record.tmux_session):
            return None

        child_env = os.environ.copy()
        child_env.setdefault("TERM", "xterm-256color")
        child_env.setdefault("COLORTERM", "truecolor")
        child_env.pop("TMUX", None)
        child_env.pop("TMUX_PANE", None)

        spawn_cwd = record.cwd if os.path.isdir(record.cwd) else None
        try:
            master_fd, proc = _spawn_pty_process(
                ["tmux", "attach-session", "-t", record.tmux_session],
                spawn_cwd,
                child_env,
                cols,
                rows,
            )
        except Exception:
            return None

        live = PtySession(record, master_fd, proc, self._on_status_change)
        with self._lock:
            raced = self._sessions.get(record.id)
            if raced is None:
                self._sessions[record.id] = live
                return live
        live.terminate(kill_tmux=False, tmux_available=self.tmux_available)
        return raced

    def get(self, session_id: str) -> Optional[PtySession]:
        with self._lock:
            return self._sessions.get(session_id)

    def require(self, session_id: str) -> PtySession:
        session = self.get(session_id)
        if session is None:
            raise NotFoundError(f"Session not found: {session_id}")
        return session

    def summarize_record(self, record: SessionRecord) -> Dict[str, Any]:
        live = self.get(record.id)
        if live is not None:
            return live.summary()
        data = record.to_dict()
        if self.use_tmux and record.tmux_session and self.has_tmux_session(record.tmux_session):
            data["status"] = SessionStatus.IDLE.value
        else:
            data["status"] = SessionStatus.EXITED.value
        data["exit_code"] = None
        data["pid"] = None
        data["last_output_at"] = None
        return data

    def write_input(self, session_id: str, text: str) -> None:
        self.require(session_id).write_input(text)

    def terminate_session(
        self,
        session_id: str,
        kill_tmux: bool = True,
        tmux_session: Optional[str] = None,
    ) -> None:
        with self._lock:
            session = self._sessions.pop(session_id, None)
        if session is not None:
            session.terminate(kill_tmux=kill_tmux, tmux_available=self.tmux_available)
        elif kill_tmux and tmux_session:
            self.kill_tmux_session(tmux_session)

    def terminate_for_worktree(self, worktree_id: str, kill_tmux: bool = True) -> None:
        with self._lock:
            matching_ids = [
                sid for sid, sess in self._sessions.items() if sess.record.worktree_id == worktree_id
            ]
        for sid in matching_ids:
            self.terminate_session(sid, kill_tmux=kill_tmux)

    def shutdown_all(self) -> None:
        self._stop_event.set()
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            session.terminate(kill_tmux=False, tmux_available=self.tmux_available)
        self._monitor_thread.join(timeout=2.0)
